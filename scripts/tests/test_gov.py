"""Regression tests for gov.py + gov_intake.py — bugs caught by /critique close
(cross-model review, 2026-05-29). Each test fails on the pre-fix code.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # scripts/

import gov  # noqa: E402
import gov_intake  # noqa: E402


# ── F3: advisory-noise must not fire on sparse telemetry ──────────────────────
def _patch_events(monkeypatch, tmp_path, rows):
    ev = tmp_path / "ev.jsonl"
    ev.write_text("x")
    monkeypatch.setattr(gov, "EVENT_LOG", ev)
    monkeypatch.setattr(gov, "load_jsonl", lambda *a, **k: rows)


def test_advisory_noise_floor_ignores_sparse(monkeypatch, tmp_path):
    rows = [{"hook": "h1", "action": "warn", "ts": "2026-05-29T00:00:00Z"}] * 5
    _patch_events(monkeypatch, tmp_path, rows)
    assert gov.advisory_noise(30) == []  # 5 fires < MIN_FIRES floor


def test_advisory_noise_flags_high_volume(monkeypatch, tmp_path):
    rows = [{"hook": "spam", "action": "warn", "ts": "2026-05-29T00:00:00Z"}] * 200
    _patch_events(monkeypatch, tmp_path, rows)
    out = gov.advisory_noise(30)
    assert out and out[0]["hook"] == "spam"


def test_advisory_noise_skips_hook_already_silent(monkeypatch, tmp_path):
    """A hook silenced weeks ago still has its old fires in the window; it is not noise now.
    Counts are equal because with fewer than 10 hooks the threshold is the top count."""
    old = {"hook": "gone", "action": "warn", "ts": "2026-10-21T08:00:00Z"}
    live = [{"hook": "live", "action": "warn", "ts": "2026-12-01T08:00:00Z"}] * 300
    _patch_events(monkeypatch, tmp_path, [old] * 300 + live)
    assert [n["hook"] for n in gov.advisory_noise(60)] == ["live"]
    # positive control: one recent fire puts the same hook back
    recent = {"hook": "gone", "action": "warn", "ts": "2026-11-30T08:00:00Z"}
    _patch_events(monkeypatch, tmp_path, [old] * 299 + [recent] + live)
    assert sorted(n["hook"] for n in gov.advisory_noise(60)) == ["gone", "live"]


def test_advisory_noise_excludes_blocking(monkeypatch, tmp_path):
    rows = [{"hook": "blocker", "action": "block", "ts": "2026-05-29T00:00:00Z"}] * 200
    _patch_events(monkeypatch, tmp_path, rows)
    assert gov.advisory_noise(30) == []  # has a block action → not advisory-only


# ── F4: Gov-ID parse must not swallow prose / bullets ─────────────────────────
def test_gov_id_ignores_prose_after_block(tmp_path):
    f = tmp_path / "r.md"
    f.write_text("# Title\n\n<!-- Gov-ID: rule:x\ngoal: real goal\nverifier: null\n"
                 "blast_radius: local\n-->\n\nSome prose.\nverifier: evals/should-not-capture\n")
    art = gov.parse_gov_id(f)
    assert art["id"] == "rule:x"
    assert art["verifier"] is None  # prose 'verifier:' after the block must not override


def test_gov_id_ignores_bullet_goal(tmp_path):
    f = tmp_path / "r.md"
    f.write_text("# Title\n\n<!-- Gov-ID: rule:y\n* goal: bullet not metadata\n"
                 "blast_radius: shared\n-->\n")
    art = gov.parse_gov_id(f)
    assert art["goal"] == ""           # '* goal:' bullet is not a field
    assert art["blast_radius"] == "shared"


# ── F6: correction intake must capture multi-line corrections ─────────────────
def test_intake_multiline_capture():
    # A correction spanning multiple lines below the tag. Pre-fix `(.+?)(?:\n|$)`
    # captured only the FIRST line; the DOTALL fix captures the whole body.
    prompt = ("fix the thing\n#f\n"
              "always grep vetoed-decisions before consolidating\n"
              "and cite the incident that drives the rule")
    c = gov_intake._extract_correction(prompt)
    assert c and "grep vetoed-decisions" in c
    assert "cite the incident" in c  # second line — only the DOTALL fix keeps it


def test_intake_same_line_still_works():
    c = gov_intake._extract_correction("#f put routing in the skill")
    assert c == "put routing in the skill"


def test_intake_no_tag_returns_none():
    assert gov_intake._extract_correction("just a normal prompt with no tag") is None


# ── shrink dry-run: only a grade() module yields a verdict ────────────────────
def _shrink_fixture(monkeypatch, tmp_path):
    (tmp_path / "good_grader.py").write_text(
        "def grade(repo):\n    return {'passed': True, 'margin': 1.0, 'evidence': 'ok'}\n")
    # A scaffold's unit test declared as its verifier: no grade(), and importing it must not happen.
    (tmp_path / "test_scaffold.py").write_text("raise RuntimeError('imported a unit test')\n")
    monkeypatch.setattr(gov, "GRADERS_ROOT", tmp_path)
    base = {"blast_radius": "local", "goal": "g", "path": "x"}
    return [{**base, "id": "rule:good", "verifier": "good_grader.py"},
            {**base, "id": "hook:unit", "verifier": "test_scaffold.py"},
            {**base, "id": "hook:flag", "verifier": "--selftest"}]


def test_run_grader_executes_real_grader(monkeypatch, tmp_path):
    _shrink_fixture(monkeypatch, tmp_path)
    assert gov.run_grader("good_grader.py")["passed"] is True  # positive control


def test_run_grader_rejects_non_grader_without_import(monkeypatch, tmp_path):
    _shrink_fixture(monkeypatch, tmp_path)
    assert gov.run_grader("test_scaffold.py") is None
    assert gov.run_grader("--selftest") is None


def test_shrink_report_counts_only_verdicts(monkeypatch, tmp_path):
    shrink = gov.gov_shrink_dryrun(_shrink_fixture(monkeypatch, tmp_path))
    section = "\n".join(gov.render_shrink(shrink))
    assert "(declares a verifier): **3**" in section
    assert "returned a verdict this run: **1**" in section
    assert section.count("no runnable goal grader") == 2


def test_report_shows_active_log_only_and_hides_expired(monkeypatch, tmp_path):
    import json as _json
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    now = _dt.now(_tz.utc)
    p = tmp_path / "lo.json"
    p.write_text(_json.dumps({
        "live-gate": (now + _td(days=3)).isoformat(),
        "dead-gate": (now - _td(minutes=1)).isoformat(),
    }))
    monkeypatch.setenv("HOOK_LOG_ONLY_FILE", str(p))
    active = gov.hook_log_only_active()
    assert set(active) == {"live-gate"}
    md = "\n".join(gov.render_log_only(active))
    assert "live-gate" in md and "dead-gate" not in md
    assert gov.render_log_only({}) == []
