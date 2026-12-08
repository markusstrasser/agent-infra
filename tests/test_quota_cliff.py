"""The meter warns when the 7d burn exhausts the window before reset, and stays quiet otherwise."""
import importlib.util
from datetime import UTC, datetime
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "session_state_refresh", Path(__file__).resolve().parents[1] / "scripts/hooks/session-state-refresh.py")
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)

NOW = 1_800_000_000.0
RESET = NOW + 4 * 86400


def rows(start_pct, end_pct, reset=RESET):
    stamps = [NOW - 20 * 3600, NOW - 10 * 3600, NOW]
    pcts = [start_pct, (start_pct + end_pct) / 2, end_pct]
    return [f"{datetime.fromtimestamp(s, UTC).isoformat()}\t\t\t{p:.0f}\t{reset:.0f}" for s, p in zip(stamps, pcts)]


def meter(tmp_path, monkeypatch, lines):
    (tmp_path / "rate-limits.tsv").write_text("\n".join(lines) + "\n")
    monkeypatch.setenv("CLAUDE_CACHE_DIR", str(tmp_path))
    return hook._read_claude_meter(NOW)


def test_fast_burn_warns(tmp_path, monkeypatch):
    assert "QUOTA-CLIFF" in meter(tmp_path, monkeypatch, rows(50, 76))  # 1.3%/h, 24% left: ~18h, reset in 4d


def test_slow_burn_is_quiet(tmp_path, monkeypatch):
    assert "QUOTA-CLIFF" not in meter(tmp_path, monkeypatch, rows(70, 72))


def test_previous_window_rows_are_ignored(tmp_path, monkeypatch):
    lines = rows(10, 60, reset=NOW - 3600)[:2] + rows(76, 76)[2:]
    assert "QUOTA-CLIFF" not in meter(tmp_path, monkeypatch, lines)
