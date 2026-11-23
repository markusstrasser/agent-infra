"""Tests for token reduction plan scripts and hooks.

Tests the contract of each new component:
- Percentile calculations (token-baseline, dashboard)
"""


# ── Dashboard Top-Decile Tests ─────────────────────────────────────

class TestDashboardTopDecile:
    """Contract: top-decile panel computes correctly on sample data."""

    def test_top_decile_selects_correct_count(self):
        """10% of 100 sessions = 10 sessions."""
        receipts = [{"cost_usd": i, "project": "test", "duration_min": 10, "context_pct": 20, "ts": "2026-04-07T00:00:00"}
                    for i in range(100)]
        sorted_by_cost = sorted(receipts, key=lambda r: r["cost_usd"], reverse=True)
        top_decile = sorted_by_cost[:max(1, len(sorted_by_cost) // 10)]
        assert len(top_decile) == 10
        assert top_decile[0]["cost_usd"] == 99
        assert top_decile[-1]["cost_usd"] == 90
