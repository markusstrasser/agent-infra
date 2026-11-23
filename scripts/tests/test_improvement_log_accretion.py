"""Tests for improvement_log_accretion.py (L1 read-only slice)."""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import improvement_log_accretion as ila  # noqa: E402


SAMPLE = """\
### [2026-01-01] HOOK: pretool bash loop guard edge case
- **Status:** [ ] proposed

### [2026-01-02] HOOK: pretool bash loop guard false positive
- **Status:** [ ] proposed

### [2025-01-01] INFRA: old open item
- **Status:** [ ] proposed

### [2026-06-01] TOKEN WASTE: something behavioral
- **Status:** [obs]
"""


def test_duplicate_cluster_detection():
    items = ila._parse_open_items(SAMPLE)
    clusters = ila.duplicate_clusters(items, threshold=0.4)
    assert len(clusters) == 1
    assert len(clusters[0]) == 2


def test_stale_open_items():
    items = ila._parse_open_items(SAMPLE)
    stale = ila.stale_items(items, today=date(2026, 6, 30), days=30)
    titles = {it.title for it in stale}
    assert any("old open item" in t for t in titles)


CLOSED_BY_APPEND = """\
### [2026-11-23] [ ] Server-prefix hook matchers match no tool
- **Status:** [ ] open
- **Closed 2026-11-23:** [x] implemented, see the Resolution line.

### [2026-11-23] [ ] Still open
- **Status:** [ ] open
- A sentence that mentions **Closed 2026-11-23:** [x] in passing is not a closing line.
"""


def test_entry_closed_by_an_appended_line_is_not_open():
    """The log is append-only at commit time, so a header's [ ] cannot be flipped in place."""
    from common.improvement_log import closed_headers

    assert closed_headers(CLOSED_BY_APPEND) == {"### [2026-11-23] [ ] Server-prefix hook matchers match no tool"}
    assert [item.title for item in ila._parse_open_items(CLOSED_BY_APPEND)] == ["[ ] Still open"]
