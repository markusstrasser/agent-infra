"""Positive control for the parallel-by-default pytest config (2026-12-02).

Without addopts the suite silently ran serially (~11 min vs ~3 min at -n 6).
"""

from __future__ import annotations

import shlex
import tomllib
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def test_pytest_defaults_to_xdist_loadgroup():
    opts = tomllib.loads(PYPROJECT.read_text())["tool"]["pytest"]["ini_options"]
    words = shlex.split(opts.get("addopts", ""))
    assert "-n" in words and words[words.index("-n") + 1] not in ("0", ""), words
    # xdist_group marks only take effect under --dist loadgroup.
    assert "loadgroup" in words, words
