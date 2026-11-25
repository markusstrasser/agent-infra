#!/usr/bin/env python3
"""questions_view.py — the focused "Questions for you" VIEW (a VIEW, not a STORE).

ADR:  decisions/2026-06-16-agent-question-convergence.md  (accepted; 0 reversals)
Plan: .claude/plans/992ed156-agent-question-convergence.md

Aggregates the question-class items the human must answer — pending decisions
(`decisions-pending/`) and tool/hook steward proposals (`~/.claude/steward-proposals/`)
— into ONE focused section, separate from loop-funnel counts. It only READS + filters +
renders; it adds NO store (reversible by deletion — the spine of the ADR). The stores
keep their native markdown; the Question dataclass is just the VIEW's lingua franca.

Two lanes:
  - standalone:  `just questions`        → prints the section (inspectable/debuggable unit)
  - surfaced:    act_drain.py imports collect_questions()+render_section() → the digest

Robustness (the HOWs the cross-model critique confirmed):
  - parser-robust: a malformed item is SKIPPED + COUNTED, never crashes the section (#13/#16/#34)
  - fail-loud:     a feeder-LEVEL read error emits [DEGRADED: <feeder>] — not silence (#18, P8)
  - atomic write:  --output writes temp + os.replace (#53)
  - envelope:      the Question dataclass renders uniformly across feeders (#15)
  - dedup:         by stable id (source,ref) + cross-feeder prompt-normalized (#20)

DUE predictions are AGENT work (operator 2026-09-23: only non-software decisions reach
the human). They populate `agent_verdicts`, which `questions_drain` works through and the
human section never renders; pulse still lists them under "Predictions due". The gated
clash feeder was removed 2026-09-23 when clash detection was cut per its pre-registered
rule (2 CLASH verdicts in 10 weeks).

Envelope placement: kept HERE, not lifted to scripts/common/, on purpose. The proven-common
bar is ≥2 *real* consumers; today there is 1 (this view). Lift to
scripts/common/question_envelope.py the moment a 2nd independent consumer needs the contract
(no speculative extraction — .claude/rules/vetoed-decisions.md).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# Module-level feeder paths — constants so tests can monkeypatch them hermetically.
STEWARD_DIR = Path.home() / ".claude" / "steward-proposals"
# A human-gated item unactioned past this many days is STALE: the loop must
# revalidate it (does the incident still recur?) or drop it. Flagged + floated
# to the top of its category — never auto-hidden (append-only; the genomics
# 2026-04-16 proposals had sat invisible for 2 months).
STALE_DAYS = 30
# HUMAN.md feeder (plan e3eceeaf-ai-python-pattern-integration): per-repo escalation
# outboxes are a READ-ONLY feeder — wakeup-cadence.md always said so; the code now agrees.
# Depth ≤2 by design; lowercase human.md variants are out of scope (unverified class).
HUMAN_MD_ROOT = Path.home() / "Projects"
# Coarse migration fence on the BLOCK (ask) date — the answer date is not derivable
# from the store. Answered blocks with an ask date before this never enter the
# awaiting-agent fold (accepted limitation, self-extinguishing; critique fold-in #5).
HUMAN_CONSUMED_CUTOFF = "2026-07-19"

# Envelope taxonomy — the four classes a human-gated question can be ABOUT.
CAT_ORDER = ("governance", "goal", "tool", "hook")
CAT_LABEL = {"governance": "Governance", "goal": "Goals", "tool": "Tools", "hook": "Hooks"}
SOURCE_LABEL = {"decisions-pending": "decision", "steward-proposals": "steward",
                "predictions": "prediction", "human-md": "human"}


# ── The envelope (the VIEW's lingua franca) ──────────────────────────────────
@dataclass(frozen=True)
class Question:
    id: str        # stable hash over (source, ref) — idempotent across runs (#20)
    source: str    # decisions-pending | steward-proposals | predictions | human-md
    category: str  # goal | tool | hook | governance (#15)
    prompt: str    # the actual question to the human
    created: str   # ISO date (YYYY-MM-DD) from filename / field / mtime
    ref: str       # path to the source item (so the human can open it)
    detail: str = ""  # optional one-line context (boundary / recommendation / class)
    supersedes: tuple[str, ...] = ()  # slugs (filename stems) this item consolidates → collapsed in the VIEW


@dataclass
class ViewResult:
    """Inspectable result: the questions, plus the two distinct notice streams."""
    questions: list[Question] = field(default_factory=list)
    degraded: list[str] = field(default_factory=list)  # feeder-LEVEL, LOUD (P8 fail-loud)
    skipped: list[str] = field(default_factory=list)    # item-level, quiet footnote count
    # W2 lane — answered asks no agent has claimed via a `consumed:` line. Kept OUT of
    # `questions` on purpose: pulse's questions_count / JSON `count` mean OPERATOR
    # questions only (critique fold-in #2). Advisory signal: "agent claimed", not verified.
    awaiting_agent: list[Question] = field(default_factory=list)
    # DUE prediction verdicts — agent work, never counted or rendered as operator
    # questions; questions_drain processes them (operator 2026-09-23).
    agent_verdicts: list[Question] = field(default_factory=list)


# ── small pure helpers (testable in isolation) ───────────────────────────────
def make_id(source: str, ref: str) -> str:
    return hashlib.sha1(f"{source}\0{ref}".encode()).hexdigest()[:12]


def _age_days(created: str) -> int | None:
    """Days since an ISO `created` date; None if unparseable (treated as not-stale)."""
    if not created:
        return None
    try:
        d = datetime.fromisoformat(created[:10]).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - d).days


def is_stale(q: "Question") -> bool:
    """THE stale predicate — single source (STALE_DAYS lives here; consumers import,
    never re-state — questions_drain.py, the render below)."""
    age = _age_days(q.created)
    return age is not None and age > STALE_DAYS


def _norm(text: str) -> str:
    """Whitespace-collapse + lowercase. An idiom (disjoint inputs from surface_gates'
    same-named helper), inlined to avoid pulling yaml into the SessionStart surface path."""
    return re.sub(r"\s+", " ", text.strip().lower())


def _truncate(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _title(text: str) -> str:
    m = re.search(r"^#\s+(.+)$", text, re.M)
    return m.group(1).strip() if m else ""


def _field_value(text: str, label: str) -> str:
    """Read a `**Label:** value`, joining soft-wrapped continuation lines (hard-wrapped
    markdown splits a sentence across physical lines). Stops at a blank line, the next
    `**field:**`, a heading, or a list item. Case-insensitive."""
    lines = text.splitlines()
    pat = re.compile(rf"\*\*{re.escape(label)}:\*\*\s*(.*)", re.I)
    for i, line in enumerate(lines):
        m = pat.search(line)
        if not m:
            continue
        parts = [m.group(1).strip()]
        for cont in lines[i + 1:]:
            s = cont.strip()
            if not s or s.startswith(("**", "#", "- ", "* ")):
                break
            parts.append(s)
        return " ".join(p for p in parts if p).strip()
    return ""


def _supersedes(text: str) -> tuple[str, ...]:
    """Parse a `**Supersedes:** slugA, slugB` field into filename-stem slugs.

    The deterministic convergence edge: an agent that writes a consolidating
    proposal declares which pending items it subsumes; the VIEW collapses them
    under it (the lifecycle `supersedes` relation, applied to the queue). No
    fuzzy auto-clustering — the semantic grouping is authored once, honored forever.
    """
    raw = _field_value(text, "Supersedes")
    if not raw:
        return ()
    toks = re.split(r"[,\s]+", raw)
    return tuple(t.strip().strip("`").removesuffix(".md") for t in toks if t.strip())


def _collapse_superseded(questions: list[Question]) -> list[Question]:
    """Drop items declared superseded by a present consolidator; annotate the
    consolidator with the count. Collapsed items are NOT lost (they remain on
    disk and are named by the consolidator) — this is convergence, not hiding."""
    slug_owner = {slug: q.id for q in questions for slug in q.supersedes}
    if not slug_owner:
        return questions
    collapsed: dict[str, int] = {}
    survivors: list[Question] = []
    for q in questions:
        stem = Path(q.ref).name.removesuffix(".md")
        owner = slug_owner.get(stem)
        if owner and owner != q.id:
            collapsed[owner] = collapsed.get(owner, 0) + 1
        else:
            survivors.append(q)
    return [
        replace(q, detail=(f"{q.detail} · " if q.detail else "") + f"consolidates {collapsed[q.id]} superseded")
        if q.id in collapsed else q
        for q in survivors
    ]


def _date_from_name(name: str) -> str:
    m = re.match(r"(\d{4}-\d{2}-\d{2})", name)
    return m.group(1) if m else ""


def _mtime_date(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d")
    except OSError:
        return ""


def _short(path: str) -> str:
    return str(path).replace(str(Path.home()), "~")


def _category(*, boundary: str = "", klass: str = "", title: str = "", body: str = "") -> str:
    """Heuristic grouping (NOT a decision — the human always sees prompt + ref and can open
    the file). Specific signals win over the blast-radius boundary."""
    hay = _norm(" ".join([klass, title, body]))
    if any(k in hay for k in ("constitution", "goals.md", "principle", "veto", "generative")):
        return "governance"
    if any(k in hay for k in ("hook", "guard", "gate")):
        return "hook"
    if any(k in hay for k in ("skill", "transport", "mcp", "/critique", "/observe", " cli")):
        return "tool"
    if any(k in hay for k in ("optimize for", "telos", "what to optimize", "direction")):
        return "goal"
    if boundary.strip().lower() in ("shared", "irreversible"):
        return "governance"  # human-gated blast radius, no clearer content signal
    return "governance"


# ── per-feeder parsers (raise → item is skipped + counted) ───────────────────
def _parse_decision(path: Path) -> Question:
    text = path.read_text(encoding="utf-8", errors="replace")
    title = _title(text)
    if not title:
        raise ValueError("no title")
    boundary = _field_value(text, "Boundary")
    openq = _field_value(text, "Open question for you")
    rec = _field_value(text, "Recommendation")
    detail_bits = []
    if boundary:
        detail_bits.append(f"boundary={boundary}")
    if rec:
        detail_bits.append(f"rec: {_truncate(rec, 80)}")
    return Question(
        id=make_id("decisions-pending", path.name),
        source="decisions-pending",
        category=_category(boundary=boundary, title=title, body=text),
        prompt=_truncate(openq or title, 200),
        created=_date_from_name(path.name) or _mtime_date(path),
        ref=str(path),
        detail=" · ".join(detail_bits),
        supersedes=_supersedes(text),
    )


def _parse_steward(path: Path) -> Question:
    text = path.read_text(encoding="utf-8", errors="replace")
    title = re.sub(r"^Steward proposal:\s*", "", _title(text), flags=re.I)
    if not title:
        raise ValueError("no title")
    klass = _field_value(text, "Class")
    found = _field_value(text, "Found")
    created = (
        _date_from_name(path.name)
        or (found[:10] if re.match(r"\d{4}-\d{2}-\d{2}", found) else "")
        or _mtime_date(path)
    )
    return Question(
        id=make_id("steward-proposals", path.name),
        source="steward-proposals",
        category=_category(klass=klass, title=title, body=text),
        prompt=_truncate(title, 200),
        created=created,
        ref=str(path),
        detail=f"class={klass}" if klass else "",
        supersedes=_supersedes(text),
    )


# ── collection (parser-robust + fail-loud) ───────────────────────────────────
def _list_md(d: Path) -> list[Path]:
    """Indirection so the feeder-level DEGRADED path is unit-testable (monkeypatch to raise)."""
    return sorted(d.glob("*.md"))


def _collect_dir(d: Path, parser, *, skip: set[str], feeder: str, result: ViewResult) -> None:
    if not d.exists():
        return  # an absent feeder = nothing pending, NOT an error (stay silent)
    try:
        files = _list_md(d)
    except OSError as e:  # feeder-LEVEL failure → fail loud (P8), do not pretend green
        result.degraded.append(f"[DEGRADED: {feeder} unreadable — {type(e).__name__}]")
        return
    for f in files:
        if f.name in skip or not f.is_file():
            continue
        try:
            result.questions.append(parser(f))
        except Exception as e:  # one bad ITEM → skip + count, never crash the section
            result.skipped.append(f"{feeder}/{f.name} ({type(e).__name__})")


def _collect_predictions(result: ViewResult) -> None:
    """DUE pre-registered predictions (predictions.py) — each is a verdict an AGENT owes
    (confirmed/refuted/partial); they go to `agent_verdicts`, not `questions`.
    Imported, NOT re-derived: predictions.due_predictions() owns the DUE rule."""
    try:
        import predictions  # scripts/ is on path (conftest / uv run / act_drain insert)
        due = predictions.due_predictions()
    except Exception as e:  # feeder-LEVEL failure → fail loud (P8)
        result.degraded.append(f"[DEGRADED: predictions unreadable — {type(e).__name__}]")
        return
    for p in due:
        pid = p.get("id", "")
        if not pid:
            continue
        change = p.get("change") or _truncate(p.get("prediction", ""), 80) or pid
        result.agent_verdicts.append(Question(
            id=make_id("predictions", pid),
            source="predictions",
            category="governance",
            prompt=_truncate(f"Resolve prediction: {change} — confirmed or refuted?", 200),
            created=p.get("check_date", ""),
            ref=f"predictions.jsonl#{pid}",
            detail=_truncate(f"predict: {p.get('prediction', '')}", 130),
        ))


# ── HUMAN.md feeder (per-repo escalation outboxes — read-only) ───────────────
# Grammar: a block starts at a `##`/`###` heading that carries an ISO date and runs
# to the next such heading. Two live shapes:
#   tagged   — the heading ends in [open] / [answered…] (`## DATE — ask  [open]`,
#              `### date · ask · [open]`; arc-agi, hutter, evolver);
#   untagged — no tag; status lives in the body (genomics, immigration-research):
#              a line-anchored `[answered…` is the operator's answer, a line-anchored
#              `consumed:` / `superseded:` is the agent's receipt, and an untagged block with neither
#              is an ask only when its title or body says so (_HUMAN_ASK_*), else FYI.
# A block is awaiting-agent when its last answer comes after its last receipt, so
# multi-round blocks (answer, receipt, answer) re-open correctly. Fenced code is
# stripped first — template examples live in fences and must never count (the
# 5-vs-2 miscount, premise scout). Sibling grammar: arc-agi/loop/human_lint.py
# (same #{2,3} + tag conventions); cross-repo import isn't possible from the hub, so
# parity is held by fixtures copied from the real formats (principle 9: vendored
# grammar behind drift tests). human_md_answer.py writes through _human_blocks.
_HUMAN_HEAD_RE = re.compile(
    r"^(?P<hashes>#{2,3})\s+(?P<title>.*\d{4}-\d{2}-\d{2}.*?)\s*"
    r"(?:\[(?P<tag>open|answered\b[^\]]*)\]\s*)?$",
    re.I,
)
_HUMAN_ANSWER_RE = re.compile(r"^\s*(?:[-*]\s+)?\[answered\b", re.I)
_HUMAN_CONSUMED_RE = re.compile(r"^\s*(?:[-*]\s+)?(?:consumed|superseded):\s*\S", re.I)
# A dated receipt mid-line also counts: roll-up blocks write `- 03:05 C2 → approved.
# consumed: 2026-10-20 13:52 — …` (genomics 10-20..23: 9 answered asks read as open).
_HUMAN_INLINE_RECEIPT_RE = re.compile(r"\b(?:consumed|superseded):\s*(?P<date>\d{4}-\d{2}-\d{2})"
                                      r"(?:\s+(?P<time>\d{1,2}:\d{2})\b)?", re.I)
# "your question" / "your heads-up" / "your answers" title an agent's reply, not an ask.
_HUMAN_ASK_TITLE_RE = re.compile(
    r"\bask\b|\?|\bcalls?\b|\byours\b|\byour\b(?!\s+(?:question|heads-up|answers?)\b)|\bneeds? you",
    re.I,
)
_HUMAN_RETIRED_TITLE_RE = re.compile(r"\bsuperseded\b|~~", re.I)
_HUMAN_ASK_BODY_RE = re.compile(
    r"^\s*(?:[-*]\s+)?\**(?:the\s+(?:only\s+)?)?(?:ask|your calls?)\b", re.I)
_HUMAN_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
# Timestamp references inside a receipt line: `2026-10-20 09:45`, `10-20 09:45`, bare `09:45`.
_HUMAN_STAMP_RE = re.compile(r"(?:(?P<y>\d{4})-)?(?:(?P<md>\d{2}-\d{2})\s+)?(?<![\d:])"
                             r"(?P<hm>\d{1,2}:\d{2})(?![\d:])")
_HUMAN_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9.]*[a-z0-9]|[a-z]")
_HUMAN_STOPWORDS = frozenset(
    "the and for with from that this into your you our not but its are was can all any "
    "one two new now ask jst session item items block answer answers question questions "
    "call calls yes no ok go".split())


@dataclass(frozen=True)
class HumanBlock:
    head: int          # 0-based line index of the heading
    end: int           # 0-based exclusive end (next block heading or EOF)
    title: str
    tag: str | None    # "open" / "answered…" on tagged headings, else None
    status: str | None  # "open" | "awaiting" | "closed" | None (FYI, not an ask)


def _strip_fences(text: str) -> str:
    """Blank out fenced code blocks (``` / ~~~) so template examples never parse.
    A fence that never closes is left as text: blanking to EOF silently hid every later
    ask and receipt (substrate HUMAN.md, 2026-10-30)."""
    src = text.splitlines()
    out: list[str] = []
    fence = None
    opened = 0
    for n, line in enumerate(src):
        s = line.lstrip()
        if fence is None and (s.startswith("```") or s.startswith("~~~")):
            fence, opened = s[:3], n
            out.append("")
            continue
        if fence is not None:
            if s.startswith(fence):
                fence = None
            out.append("")
            continue
        out.append(line)
    if fence is not None:
        out[opened:] = src[opened:]
    return "\n".join(out)


def _human_block_status(title: str, tag: str | None, body: list[str],
                        receipts: list[float]) -> str | None:
    answers = [j for j, line in enumerate(body) if _HUMAN_ANSWER_RE.match(line)]
    if tag and tag.startswith("answered"):
        answers.insert(0, -1)  # the heading tag is the first answer
    if answers:
        return "awaiting" if not receipts or max(receipts) < answers[-1] else "closed"
    if receipts:
        return "closed"
    if tag == "open":
        return "open"
    if tag is None and not _HUMAN_RETIRED_TITLE_RE.search(title) and (
        _HUMAN_ASK_TITLE_RE.search(title) or any(_HUMAN_ASK_BODY_RE.match(line) for line in body)
    ):
        return "open"
    return None


def _human_stamp(title: str) -> tuple[str, str] | None:
    """(YYYY-MM-DD, HH:MM) of a heading, or None when it carries no clock time."""
    d = _HUMAN_DATE_RE.search(title)
    if d is None:
        return None
    t = re.search(r"(?<![\d:])(\d{1,2}):(\d{2})(?![\d:])", title[d.end():])
    return (d.group(0), f"{int(t.group(1)):02d}:{t.group(2)}") if t else None


def _human_tokens(s: str) -> set[str]:
    return {t for t in _HUMAN_TOKEN_RE.findall(s.lower())
            if t not in _HUMAN_STOPWORDS and not re.fullmatch(r"[\d.]+", t)}


def _receipt_targets(line: str, host_date: str, earlier: dict[tuple[str, str], list[int]],
                     titles: list[str]) -> list[int] | None:
    """Earlier blocks a receipt line closes: those whose heading stamp the line cites AND
    whose title shares a word with it, because roll-ups mix ask stamps with answer and
    receipt clock times (`09:45 PGC mirror → 14:31 "ok do" … consumed: 2026-10-20 15:50`,
    where 15:50 is another ask). [] = the receipt is its host's. None = its receipt slot
    names another ask without a shared word (`consumed: 2026-10-20 20:20 item 5 umbrella
    rule`): the stamp may be the receipt's own clock time, so it closes nothing — neither
    that ask nor its host. Both wrong closes are silent; an extra open row is not."""
    rm = _HUMAN_INLINE_RECEIPT_RE.search(line)
    strong = None
    if rm and rm.group("time"):
        h, mi = rm.group("time").split(":")
        strong = (rm.group("date"), f"{int(h):02d}:{mi}")
    words = _human_tokens(line)
    confirmed: set[int] = set()
    for m in _HUMAN_STAMP_RE.finditer(line):
        if m.group("y") and not m.group("md"):
            continue  # `2026-10` swallowed as year + no month-day: not a stamp
        year = m.group("y") or host_date[:4]
        md = m.group("md") or host_date[5:]
        h, mi = m.group("hm").split(":")
        key = (f"{year}-{md}", f"{int(h):02d}:{mi}")
        confirmed |= {b for b in earlier.get(key, []) if words & _human_tokens(titles[b])}
    if confirmed:
        return sorted(confirmed)
    return None if strong and earlier.get(strong) else []


def _cites_stamp(line: str, host_date: str, stamp: tuple[str, str]) -> bool:
    """True when *line* names *stamp* (date + clock time) among its timestamp references."""
    for m in _HUMAN_STAMP_RE.finditer(line):
        if m.group("y") and not m.group("md"):
            continue
        h, mi = m.group("hm").split(":")
        key = (f"{m.group('y') or host_date[:4]}-{m.group('md') or host_date[5:]}",
               f"{int(h):02d}:{mi}")
        if key == stamp:
            return True
    return False


def _human_blocks(text: str) -> list[HumanBlock]:
    """Every dated HUMAN.md block with its derived status (one grammar for reader + writer).
    Receipts are attributed file-wide: a receipt that names an earlier ask closes that ask
    (at +inf, after all its answers) instead of its host block."""
    lines = _strip_fences(text).splitlines()
    heads = [(i, m) for i, line in enumerate(lines) if (m := _HUMAN_HEAD_RE.match(line))]
    spans = [(i, heads[n + 1][0] if n + 1 < len(heads) else len(lines)) for n, (i, _) in enumerate(heads)]
    titles = [m.group("title").strip().strip("·—- ") for _, m in heads]
    receipts: list[list[float]] = [[] for _ in heads]
    earlier: dict[tuple[str, str], list[int]] = {}
    for n, (i, end) in enumerate(spans):
        dm = _HUMAN_DATE_RE.search(titles[n])
        host_date = dm.group(0) if dm else ""
        host_stamp = _human_stamp(titles[n])
        for j, line in enumerate(lines[i + 1 : end]):
            inline = _HUMAN_INLINE_RECEIPT_RE.search(line)
            if not (_HUMAN_CONSUMED_RE.match(line) or inline):
                continue
            targets = _receipt_targets(line, host_date, earlier, titles) if host_date else []
            # A receipt that cites its host's own stamp closes the host too, even when it
            # also names an earlier ask (genomics 2026-11-25: "consumed: … 01:28 — the 00:14
            # block's receipt covers this" closed only the 00:14 ask and left 01:28 open).
            own = bool(host_stamp) and _cites_stamp(line, host_date, host_stamp)
            for b in targets or []:
                receipts[b].append(float("inf"))
            if not targets and targets is not None or own:
                receipts[n].append(j)
        if (stamp := _human_stamp(titles[n])):
            earlier.setdefault(stamp, []).append(n)
    blocks: list[HumanBlock] = []
    for n, ((i, end), (_, m)) in enumerate(zip(spans, heads)):
        tag = (m.group("tag") or "").lower() or None
        status = _human_block_status(titles[n], tag, lines[i + 1 : end], receipts[n])
        blocks.append(HumanBlock(head=i, end=end, title=titles[n], tag=tag, status=status))
    return blocks


def _parse_human_md(path: Path, text: str, result: ViewResult) -> None:
    """Parse one HUMAN.md into open questions + answered-awaiting-agent rows."""
    repo = path.parent.name
    lines = _strip_fences(text).splitlines()
    for block in _human_blocks(text):
        if block.status not in ("open", "awaiting"):
            continue
        body = "\n".join(lines[block.head + 1 : block.end])
        date_m = _HUMAN_DATE_RE.search(block.title)
        created = date_m.group(0) if date_m else ""
        prompt = _truncate(block.title, 200)
        cat = _field_value(body, "category") or ""
        q = Question(
            id=make_id("human-md", f"{path}:{created}:{_norm(prompt)[:60]}"),
            source="human-md",
            category=cat if cat in CAT_ORDER else "goal",
            prompt=prompt,
            created=created,
            ref=f"{path}:{block.head + 1}",
            detail=f"repo={repo}",
        )
        if block.status == "open":
            result.questions.append(q)
        elif created >= HUMAN_CONSUMED_CUTOFF:
            result.awaiting_agent.append(q)


def _collect_human_md(result: ViewResult, *, root: Path | None = None) -> None:
    root = root or HUMAN_MD_ROOT
    try:
        files = sorted(set(root.glob("*/HUMAN.md")) | set(root.glob("*/*/HUMAN.md")))
    except OSError as e:  # root-level discovery failure → fail loud (P8)
        result.degraded.append(f"[DEGRADED: human-md unreadable — {type(e).__name__}]")
        return
    for f in files:
        try:
            _parse_human_md(f, f.read_text(encoding="utf-8", errors="replace"), result)
        except Exception as e:  # one bad FILE → skip + count, never crash the section
            result.skipped.append(f"human-md/{f.parent.name} ({type(e).__name__})")


def _dedup(questions: list[Question]) -> list[Question]:
    """Dedup by stable id, then by normalized prompt across feeders. More-structured
    sources win (decisions-pending > steward > predictions > human-md)."""
    rank = {"decisions-pending": 0, "steward-proposals": 1, "predictions": 2, "human-md": 3}
    seen_id: set[str] = set()
    seen_prompt: set[str] = set()
    out: list[Question] = []
    for q in sorted(questions, key=lambda x: rank.get(x.source, 9)):
        if q.id in seen_id:
            continue
        pk = _norm(q.prompt)
        if pk and pk in seen_prompt:
            continue
        seen_id.add(q.id)
        if pk:
            seen_prompt.add(pk)
        out.append(q)
    return out


def collect_questions(repo: str | Path = REPO) -> ViewResult:
    result = ViewResult()
    _collect_dir(
        Path(repo) / "decisions-pending", _parse_decision,
        skip={"README.md"}, feeder="decisions-pending", result=result,
    )
    _collect_dir(
        STEWARD_DIR, _parse_steward,
        skip=set(), feeder="steward-proposals", result=result,
    )
    _collect_predictions(result)
    _collect_human_md(result)
    result.questions = _collapse_superseded(_dedup(result.questions))
    return result


# ── rendering ────────────────────────────────────────────────────────────────
def render_section(result: ViewResult) -> str | None:
    """The focused 'Questions for you' markdown, or None when there is nothing to show."""
    if not result.questions and not result.degraded and not result.awaiting_agent:
        return None
    lines = [
        "## Questions for you",
        "_Human-gated items aggregated from pending decisions + steward proposals "
        "(a VIEW, not a store — ADR 2026-06-16-agent-question-convergence)._",
        "",
    ]
    for d in result.degraded:  # LOUD first — a dead feeder must not read as "all clear"
        lines.append(f"> ⚠ {d}")
    if result.degraded:
        lines.append("")
    n_stale = sum(1 for q in result.questions if is_stale(q))
    if n_stale:
        # Staleness is a defect to DRAIN, not a flag to display — surface the verb
        # where the flag is shown (plan 17d2a35c-middle-manager-harvests).
        lines.append(
            f"_→ {n_stale} stale — drain: "
            "`just -f ~/Projects/agent-infra/justfile questions-drain --dispatch`_"
        )
        lines.append("")

    by_cat: dict[str, list[Question]] = {}
    for q in result.questions:
        by_cat.setdefault(q.category, []).append(q)
    for cat in list(CAT_ORDER) + [c for c in by_cat if c not in CAT_ORDER]:
        items = by_cat.get(cat)
        if not items:
            continue
        lines.append(f"### {CAT_LABEL.get(cat, cat.title())} ({len(items)})")
        # STALE items float to the top of their category (revalidate-or-drop),
        # then most-recent first. Flagged, never hidden.
        def _sort_key(x: Question) -> tuple[bool, str]:
            return (is_stale(x), x.created)

        for q in sorted(items, key=_sort_key, reverse=True):
            age = _age_days(q.created)
            src = SOURCE_LABEL.get(q.source, q.source)
            stale = f"⚠ STALE {age}d — revalidate or drop · " if is_stale(q) else ""
            lines.append(f"- {stale}**{q.prompt}**")
            sub = f"  ↳ {src} · {q.created or '?'} · `{_short(q.ref)}`"
            if q.detail:
                sub += f" · {q.detail}"
            lines.append(sub)
        lines.append("")
    if result.awaiting_agent:
        # The mirror lane: operator already answered; an AGENT owes the pickup.
        # Rendered separately so it never inflates the operator's question count.
        lines.append(f"### Answers waiting on agents ({len(result.awaiting_agent)})")
        lines.append("_Answered asks with no `consumed:` line — pick up, or record "
                     "`consumed: <date> <ref> — deferred: <why>`._")
        for q in sorted(result.awaiting_agent, key=lambda x: x.created, reverse=True):
            lines.append(f"- **{q.prompt}**")
            lines.append(f"  ↳ {q.detail} · {q.created or '?'} · `{_short(q.ref)}`")
        lines.append("")
    if result.skipped:
        shown = ", ".join(result.skipped[:5])
        more = f" (+{len(result.skipped) - 5} more)" if len(result.skipped) > 5 else ""
        lines.append(f"_({len(result.skipped)} item(s) skipped — unparseable: {shown}{more})_")
    return "\n".join(lines).rstrip() + "\n"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def main() -> int:
    ap = argparse.ArgumentParser(description="Focused 'Questions for you' VIEW over human-gated stores")
    ap.add_argument("--repo", default=str(REPO))
    ap.add_argument("--json", action="store_true", help="structured form (the machine lane)")
    ap.add_argument("--output", help="write section to file (atomic temp+rename)")
    ap.add_argument("--stale", action="store_true",
                    help=f"only items unactioned >{STALE_DAYS}d (the questions-drain work-list)")
    args = ap.parse_args()

    result = collect_questions(args.repo)
    if args.stale:
        result.questions = [q for q in result.questions if is_stale(q)]
    if args.json:
        print(json.dumps({
            "questions": [asdict(q) for q in result.questions],
            "degraded": result.degraded,
            "skipped": result.skipped,
            # `count` = OPERATOR questions only (stable contract); the agent-owed
            # lane is additive under its own keys.
            "count": len(result.questions),
            "awaiting_agent": [asdict(q) for q in result.awaiting_agent],
            "awaiting_count": len(result.awaiting_agent),
            "agent_verdicts": [asdict(q) for q in result.agent_verdicts],
        }, indent=2))
        return 0

    section = render_section(result)
    if not section:
        print("No open questions — all clear.")
        return 0
    if args.output:
        _atomic_write(Path(args.output), section)
        print(f"[questions] wrote {len(result.questions)} question(s) → {args.output}")
    else:
        sys.stdout.write(section)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
