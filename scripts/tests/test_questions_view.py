"""Tests for questions_view.py — the focused 'Questions for you' VIEW.

Covers the 5 robustness HOWs the cross-model critique confirmed (ADR
2026-06-16-agent-question-convergence): envelope id stability, parser-robustness
(skip+count), fail-loud feeder errors, dedup, and the agent lane for due predictions.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # scripts/

import questions_view as qv  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_ambient_feeders(monkeypatch, tmp_path):
    """Hermetic by default: don't let the real predictions.jsonl leak
    into count assertions. Tests that exercise those feeders override these explicitly."""
    import predictions
    monkeypatch.setattr(predictions, "LEDGER", tmp_path / "_no_predictions.jsonl")
    monkeypatch.setattr(qv, "HUMAN_MD_ROOT", tmp_path / "_no_projects")
    monkeypatch.setattr(qv, "STEWARD_DIR", tmp_path / "_no_steward")

DECISION = """# Fix the rate-limit gate — pgrep over-counts, gate stuck closed

**Boundary:** shared — edits skills/improve/SKILL.md
**Recommendation:** swap `pgrep -lf claude` for `pgrep -x claude`
**Open question for you:** total claude processes or headless-dispatch load only?
**Reversible?** Yes, one-line revert.
**Evidence:** live measurement 1130 vs 21
"""

STEWARD = """# Steward proposal: LLM hooks on the metered API are silently dead

**Found:** 2026-06-15
**Class:** silent dead infra / false-coverage confidence
**Reversible:** yes

## Finding
The metered key returns credit-too-low; any hook calling it is a silent no-op.
"""


# ── envelope id stability (#20) ──────────────────────────────────────────────
def test_make_id_stable_and_distinct():
    a = qv.make_id("decisions-pending", "x.md")
    assert a == qv.make_id("decisions-pending", "x.md")  # idempotent
    assert a != qv.make_id("steward-proposals", "x.md")  # source-scoped
    assert a != qv.make_id("decisions-pending", "y.md")  # ref-scoped


# ── decision parse + category + prompt = the open-question line ───────────────
def test_parse_decision(tmp_path):
    p = tmp_path / "2026-06-15-rate-gate.md"
    p.write_text(DECISION)
    q = qv._parse_decision(p)
    assert q.source == "decisions-pending"
    assert q.created == "2026-06-15"  # from filename, not mtime
    assert "total claude processes" in q.prompt  # open-question line wins over title
    assert "boundary=shared" in q.detail
    assert q.category in qv.CAT_ORDER


def test_parse_steward_strips_prefix(tmp_path):
    p = tmp_path / "2026-06-15-dead-hooks.md"
    p.write_text(STEWARD)
    q = qv._parse_steward(p)
    assert not q.prompt.lower().startswith("steward proposal")  # prefix stripped
    assert "silently dead" in q.prompt
    assert q.created == "2026-06-15"
    assert "class=" in q.detail


# ── parser-robust: one malformed item is skipped + counted, others survive (#13/#16/#34)
def test_malformed_item_skipped_not_crash(tmp_path, monkeypatch):
    dp = tmp_path / "decisions-pending"
    dp.mkdir()
    (dp / "2026-06-15-good.md").write_text(DECISION)
    (dp / "2026-06-15-bad.md").write_text("no title here, just prose\n")  # no `# ` → ValueError
    (dp / "README.md").write_text("# README\nskip me")  # explicitly skipped
    monkeypatch.setattr(qv, "STEWARD_DIR", tmp_path / "nonexistent-steward")
    result = qv.collect_questions(tmp_path)
    assert len(result.questions) == 1  # only the good one
    assert len(result.skipped) == 1 and "bad.md" in result.skipped[0]
    assert result.degraded == []  # a bad item is NOT a feeder failure


# ── fail-loud: a feeder-LEVEL read error emits [DEGRADED], never silent (#18, P8) ──
def test_feeder_unreadable_is_loud(tmp_path, monkeypatch):
    dp = tmp_path / "decisions-pending"
    dp.mkdir()
    (dp / "2026-06-15-good.md").write_text(DECISION)

    def _boom(_d):
        raise OSError("permission denied")

    monkeypatch.setattr(qv, "_list_md", _boom)
    monkeypatch.setattr(qv, "STEWARD_DIR", tmp_path / "nonexistent-steward")
    result = qv.collect_questions(tmp_path)
    assert result.questions == []
    assert any("DEGRADED" in d and "decisions-pending" in d for d in result.degraded)
    # and a degraded result still renders (loud), not None
    section = qv.render_section(result)
    assert section and "⚠" in section


# ── absent feeder = silent green (not an error) ──────────────────────────────
def test_absent_feeder_silent(tmp_path, monkeypatch):
    monkeypatch.setattr(qv, "STEWARD_DIR", tmp_path / "nope")
    result = qv.collect_questions(tmp_path / "also-nope")
    assert result.questions == [] and result.degraded == [] and result.skipped == []
    assert qv.render_section(result) is None


# ── dedup by id (#20) ────────────────────────────────────────────────────────
def test_dedup_by_id():
    q = qv.Question(id="dup", source="decisions-pending", category="governance",
                    prompt="a", created="2026-06-15", ref="x")
    assert len(qv._dedup([q, q])) == 1


def test_dedup_cross_feeder_structured_wins():
    qd = qv.Question(id="i1", source="decisions-pending", category="tool",
                     prompt="Same Question Text", created="2026-06-15", ref="d.md")
    qs = qv.Question(id="i2", source="steward-proposals", category="tool",
                     prompt="same question text", created="2026-06-15", ref="s.md")
    out = qv._dedup([qs, qd])
    assert len(out) == 1 and out[0].source == "decisions-pending"  # structured source wins


# ── render: grouping + empty contract ────────────────────────────────────────
def test_render_groups_and_header(tmp_path, monkeypatch):
    dp = tmp_path / "decisions-pending"
    dp.mkdir()
    (dp / "2026-06-15-rate-gate.md").write_text(DECISION)
    monkeypatch.setattr(qv, "STEWARD_DIR", tmp_path / "no-steward")
    section = qv.render_section(qv.collect_questions(tmp_path))
    assert section.startswith("## Questions for you")
    assert "###" in section  # at least one category group
    assert "`" in section    # ref is shown (clickable)


def test_render_empty_is_none():
    assert qv.render_section(qv.ViewResult()) is None


# ── predictions feeder: DUE predictions are agent work (agent_verdicts lane) ──
def test_predictions_feeder_due_only(tmp_path, monkeypatch):
    import json as _json

    import predictions
    ledger = tmp_path / "predictions.jsonl"
    rows = [
        {"id": "2020-01-01-old", "kind": "prediction", "change": "past change",
         "prediction": "X happens", "check_date": "2020-01-01"},
        {"id": "2099-01-01-future", "kind": "prediction", "change": "future change",
         "prediction": "Y happens", "check_date": "2099-01-01"},
    ]
    ledger.write_text("\n".join(_json.dumps(r) for r in rows) + "\n")
    monkeypatch.setattr(predictions, "LEDGER", ledger)
    monkeypatch.setattr(qv, "STEWARD_DIR", tmp_path / "no-steward")
    result = qv.collect_questions(tmp_path / "no-decisions")
    assert not [q for q in result.questions if q.source == "predictions"]  # agent work, not operator
    preds = result.agent_verdicts
    assert len(preds) == 1  # only the DUE (past) one; the future one is not due
    assert "past change" in preds[0].prompt and preds[0].category == "governance"


def test_predictions_resolved_excluded(tmp_path, monkeypatch):
    import json as _json

    import predictions
    ledger = tmp_path / "predictions.jsonl"
    rows = [
        {"id": "2020-01-01-x", "kind": "prediction", "change": "c",
         "prediction": "p", "check_date": "2020-01-01"},
        {"id": "2020-01-01-x", "kind": "resolution", "status": "confirmed", "note": "done"},
    ]
    ledger.write_text("\n".join(_json.dumps(r) for r in rows) + "\n")
    monkeypatch.setattr(predictions, "LEDGER", ledger)
    monkeypatch.setattr(qv, "STEWARD_DIR", tmp_path / "no-steward")
    result = qv.collect_questions(tmp_path / "no-decisions")
    assert not result.agent_verdicts  # resolved → not DUE


# ── stale predicate + drain hint (plan 17d2a35c-middle-manager-harvests) ────
def test_is_stale_predicate():
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(timezone.utc) - timedelta(days=qv.STALE_DAYS + 5)).strftime("%Y-%m-%d")
    fresh = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    mk = lambda created: qv.Question(  # noqa: E731
        id="x", source="steward-proposals", category="tool",
        prompt="p", created=created, ref="/tmp/x.md",
    )
    assert qv.is_stale(mk(old))
    assert not qv.is_stale(mk(fresh))
    assert not qv.is_stale(mk(""))          # unparseable → not-stale (never crash)
    assert not qv.is_stale(mk("garbage"))


def test_render_surfaces_drain_verb_when_stale():
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(timezone.utc) - timedelta(days=qv.STALE_DAYS + 5)).strftime("%Y-%m-%d")
    q = qv.Question(id="x", source="steward-proposals", category="tool",
                    prompt="ancient proposal", created=old, ref="/tmp/x.md")
    section = qv.render_section(qv.ViewResult(questions=[q]))
    assert "questions-drain --dispatch" in section
    assert "STALE" in section


def test_render_no_drain_verb_when_fresh():
    from datetime import datetime, timezone
    fresh = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    q = qv.Question(id="x", source="steward-proposals", category="tool",
                    prompt="new proposal", created=fresh, ref="/tmp/x.md")
    section = qv.render_section(qv.ViewResult(questions=[q]))
    assert "questions-drain" not in section


# ── human-md feeder (plan e3eceeaf: W1 open asks + W2 awaiting-agent fold) ───
ARC_STYLE = """# HUMAN.md — escalation outbox

Format (status tag: open | answered):
```
## YYYY-MM-DD HH:MM — <one-line ask>  STATUS
the call: <question>  [open]
```

## 2026-07-20 09:00 — Approve the eval budget bump  [open]
context: stage-2 needs $80
the call: yes/no?

## 2026-07-20 10:00 — Pick the corpus cutover date  [answered: Aug 1, go]
context: blocking the sync rewrite

## 2026-07-21 08:00 — Name the held-out reserve size  [answered: 20%]
consumed: 2026-07-21 abc1234 — reserve wired into splitter
"""

HUTTER_STYLE = """# HUMAN.md

### 2026-07-20 · restart the grinder with wider beam? · [open]
context: beam=8 plateaued

### 2026-07-01 · old pre-cutoff ask · [answered: yes]
never consumed, but ask predates the cutoff fence
"""


def _mk_projects(tmp_path, **files):
    root = tmp_path / "projects"
    for repo, text in files.items():
        d = root / repo
        d.mkdir(parents=True)
        (d / "HUMAN.md").write_text(text)
    return root


def test_human_md_open_asks_surface_both_grammars(tmp_path, monkeypatch):
    root = _mk_projects(tmp_path, arc=ARC_STYLE, hutter=HUTTER_STYLE)
    monkeypatch.setattr(qv, "HUMAN_MD_ROOT", root)
    result = qv.collect_questions(tmp_path)  # empty repo → only human-md feeds
    prompts = [q.prompt for q in result.questions]
    assert any("eval budget bump" in p for p in prompts)      # ## — style
    assert any("wider beam" in p for p in prompts)            # ### · style
    assert all(q.source == "human-md" for q in result.questions)
    assert len(result.questions) == 2  # fenced template line never counts


def test_human_md_fenced_template_excluded(tmp_path, monkeypatch):
    fence_only = "# H\n\n```\n## 2026-01-01 — template example  [open]\n```\n"
    monkeypatch.setattr(qv, "HUMAN_MD_ROOT", _mk_projects(tmp_path, r=fence_only))
    result = qv.collect_questions(tmp_path)
    assert result.questions == [] and result.awaiting_agent == []


def test_human_md_awaiting_agent_fold(tmp_path, monkeypatch):
    monkeypatch.setattr(qv, "HUMAN_MD_ROOT", _mk_projects(tmp_path, arc=ARC_STYLE, hutter=HUTTER_STYLE))
    result = qv.collect_questions(tmp_path)
    waiting = [q.prompt for q in result.awaiting_agent]
    # answered post-cutoff without consumed: → awaiting
    assert any("corpus cutover" in p for p in waiting)
    # answered WITH consumed: → not awaiting; pre-cutoff answered → grandfathered out
    assert not any("held-out reserve" in p for p in waiting)
    assert not any("old pre-cutoff" in p for p in waiting)
    assert len(result.awaiting_agent) == 1
    # awaiting rows never leak into the operator-question count
    assert not any("corpus cutover" in q.prompt for q in result.questions)


def test_human_md_awaiting_renders_own_subsection(tmp_path, monkeypatch):
    monkeypatch.setattr(qv, "HUMAN_MD_ROOT", _mk_projects(tmp_path, arc=ARC_STYLE))
    result = qv.collect_questions(tmp_path)
    section = qv.render_section(result)
    assert "Answers waiting on agents (1)" in section
    assert "consumed:" in section  # the pickup instruction names the marker


def test_human_md_nested_depth2_found(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    d = root / "anim" / "evolver"
    d.mkdir(parents=True)
    (d / "HUMAN.md").write_text("## 2026-07-20 — nested ask  [open]\n")
    monkeypatch.setattr(qv, "HUMAN_MD_ROOT", root)
    result = qv.collect_questions(tmp_path)
    assert len(result.questions) == 1 and "nested ask" in result.questions[0].prompt


def test_human_md_bad_file_skipped_not_crash(tmp_path, monkeypatch):
    root = _mk_projects(tmp_path, ok=ARC_STYLE)
    bad = root / "bad"
    bad.mkdir()
    (bad / "HUMAN.md").mkdir()  # a DIRECTORY named HUMAN.md → read_text raises
    monkeypatch.setattr(qv, "HUMAN_MD_ROOT", root)
    result = qv.collect_questions(tmp_path)
    assert any("human-md/bad" in s for s in result.skipped)
    assert any("eval budget bump" in q.prompt for q in result.questions)  # peer survives


UNTAGGED_STYLE = """# HUMAN.md — asks for the operator

## 2026-10-15 10:55 — P2.1 donor-ship design: three calls
Answer with `[answered: a | b]`.

## 2026-10-15 12:10 — FYI: storage census landed
Nothing to decide here.

## [ask 2026-09-19 13:40] Modal workspace is DISABLED
Body.

## [ask 2026-09-24 19:30] phewas carry-forward?
superseded: 2026-09-24 22:05 — no answer needed

### 2. Decide: build the panel? — **SUPERSEDED by item A above (2026-06-25)**

## 2026-10-15 04:05 JST — morning decisions
1. pick one
[answered 10-16 10:49: "4 not yet."]
consumed: 2026-10-16 04:05 — item 4 stays closed

## 2026-10-15 07:24 JST — probe: two design calls
[answered 10-16 10:49: "why?"]
consumed: 2026-10-16 07:24-p15 — question, not a yes
[answered 10-16 11:10: "API seems fine"]

## 2026-10-16 02:58 — Disk at 15 GB free
- **Ask (19:11):** retire the exports?
  - consumed: 2026-10-16 19:47 — V45 retires them
"""


def test_human_md_untagged_grammar_reads_body_status(tmp_path, monkeypatch):
    """genomics/immigration HUMAN.md carry no heading tag (2026-10-19: 0 rows parsed)."""
    monkeypatch.setattr(qv, "HUMAN_MD_ROOT", _mk_projects(tmp_path, genomics=UNTAGGED_STYLE))
    result = qv.collect_questions(tmp_path)
    assert sorted(q.prompt for q in result.questions) == [
        "2026-10-15 10:55 — P2.1 donor-ship design: three calls",  # template in backticks ≠ answer
        "[ask 2026-09-19 13:40] Modal workspace is DISABLED",
    ]
    # answer after the last receipt re-opens the block for the agent; FYI never surfaces
    assert [q.prompt for q in result.awaiting_agent] == [
        "2026-10-15 07:24 JST — probe: two design calls",
    ]


ROLLUP_STYLE = """# HUMAN.md

## 2026-10-19 20:05 JST — B2 copy of the 78 AT_RISK datasets
Ask: GO to copy them to B2?

## 2026-10-20 03:05 JST — C2 build blocked (delete 13.75 GiB?)
Decision: may I delete both paths?

## 2026-10-20 09:45 — retire the PGC mirror?
Decision 4: retire or keep.

## 2026-10-20 15:50 — worktrees resolved; two questions
Ask: REVEL — wire it or retire it?

## 2026-10-20 23:15 — Codex usage limit and credits exhausted (operator account)
Ask: buy credits?

## 2026-10-20 13:45 — your answers in chat, and what I did
- 03:05 C2 → approved. consumed: 2026-10-20 13:52 — deleted the release; build running.
- 10-19 20:05 B2 copy → GO. consumed: 2026-10-20 15:10 P3.24 — copied 35 datasets.
- 09:45 PGC mirror → 14:31 "ok do". consumed: 2026-10-20 15:50 — lane retired the keys.

## 2026-10-21 22:30 — your 22:17 answers, recorded
- consumed: 2026-10-20 23:15 Codex credits — no; DeepSeek lanes for now.
- **Ask:** keep the lane cap at two?

## 2026-10-21 23:05 — one older defect needs your call
- consumed: 2026-10-21 22:30 umbrella rule — lands next batch.
- **Your call:** withhold, union, or leave?

## 2026-10-22 08:00 — nightly suite green
- consumed: 2026-10-21 22:30 — suite passed.

## 2026-10-22 00:39 — dbNSFP addendum: what it is for (your question)
It supplies two predictors.

## 2026-10-23 00:12 JST — AlphaGenome Atlas bulk file: one download only you can do
The only ask: paste the link here.
"""


def test_human_md_rollup_receipts_close_the_ask_they_name(tmp_path, monkeypatch):
    """genomics 10-20..23: answers recorded in roll-up blocks left 9 asks reading open,
    and asks phrased "The only ask:" never surfaced."""
    monkeypatch.setattr(qv, "HUMAN_MD_ROOT", _mk_projects(tmp_path, genomics=ROLLUP_STYLE))
    result = qv.collect_questions(tmp_path)
    assert sorted(q.prompt for q in result.questions) == [
        # the PGC line's receipt time 15:50 collides with this ask; the word-confirmed
        # 09:45 stamp wins, so this ask stays open
        "2026-10-20 15:50 — worktrees resolved; two questions",
        # two receipt-slot stamps cite 22:30 with no shared title word: each may be a
        # clock time, so neither closes the 22:30 ask nor its own host
        "2026-10-21 22:30 — your 22:17 answers, recorded",
        "2026-10-21 23:05 — one older defect needs your call",
        # "The only ask:" body; "your question" title stays FYI
        "2026-10-23 00:12 JST — AlphaGenome Atlas bulk file: one download only you can do",
    ]


def test_human_md_receipt_citing_own_stamp_closes_its_host(tmp_path, monkeypatch):
    """genomics 2026-11-25: a receipt naming both its host's stamp and an earlier ask's
    stamp closed only the earlier ask, so the host stayed listed as open."""
    text = ("## 2026-10-22 00:14 — dbNSFP needs your registration\n"
            "- **Ask:** register and send the link.\n\n"
            "## 2026-10-22 01:28 — dbNSFP: send the ZIP link\n"
            "- Please request the ZIP link.\n"
            "- consumed: 2026-11-25 dbNSFP ZIP 01:28 — superseded: the 00:14 block's "
            "receipt covers this dbNSFP block.\n")
    monkeypatch.setattr(qv, "HUMAN_MD_ROOT", _mk_projects(tmp_path, genomics=text))
    result = qv.collect_questions(tmp_path)
    assert [q.prompt for q in result.questions] == []


def test_human_md_unclosed_fence_does_not_swallow_later_asks(tmp_path, monkeypatch):
    text = ("## 2026-06-28 — log\n```bash\nrun thing\n\n"
            "## 2026-06-29 10:00 — Ask: keep the archive?\nbody\n")
    monkeypatch.setattr(qv, "HUMAN_MD_ROOT", _mk_projects(tmp_path, r=text))
    result = qv.collect_questions(tmp_path)
    assert [q.prompt for q in result.questions] == ["2026-06-29 10:00 — Ask: keep the archive?"]


def test_human_md_absent_root_silent(tmp_path, monkeypatch):
    monkeypatch.setattr(qv, "HUMAN_MD_ROOT", tmp_path / "nowhere")
    result = qv.collect_questions(tmp_path)
    assert result.degraded == [] and result.questions == []


def test_agent_verdicts_never_render_as_operator_questions():
    """Operator 2026-09-23: only non-software decisions reach the human section."""
    verdict = qv.Question(id="p1", source="predictions", category="governance",
                          prompt="Resolve prediction: X — confirmed or refuted?",
                          created="2020-01-01", ref="predictions.jsonl#p1")
    assert qv.render_section(qv.ViewResult(agent_verdicts=[verdict])) is None


def test_drain_work_list_includes_due_predictions(monkeypatch, tmp_path):
    import questions_drain as qd
    verdict = qv.Question(id="p1", source="predictions", category="governance",
                          prompt="Resolve prediction: X", created="2026-09-20",
                          ref="predictions.jsonl#p1")
    fresh_op = qv.Question(id="s1", source="steward-proposals", category="hook",
                           prompt="fresh", created="2099-01-01", ref="s.md")
    monkeypatch.setattr(qd.questions_view, "collect_questions",
                        lambda repo: qv.ViewResult(questions=[fresh_op], agent_verdicts=[verdict]))
    assert qd._stale_items(tmp_path) == [verdict]  # due verdict at any age; fresh operator item not stale
