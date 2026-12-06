"""Positive and negative controls for doctor.check_agent_gitconfig."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import doctor


def _seed_clean_home(home: Path) -> None:
    (home / ".claude").mkdir(parents=True)
    (home / ".codex").mkdir(parents=True)
    (home / ".gitconfig.common").write_text("[user]\n\tname = Test\n", encoding="utf-8")
    (home / ".gitconfig").write_text(
        "# comment\n[include]\n\tpath = ~/.gitconfig.common\n[diff]\n\texternal = difft\n",
        encoding="utf-8",
    )
    (home / ".claude" / "agent-env.gitconfig").write_text(
        "[include]\n\tpath = ~/.gitconfig.common\n[core]\n\tpager = cat\n",
        encoding="utf-8",
    )
    (home / ".codex" / "config.toml").write_text(
        '[shell_environment_policy.set]\nGIT_CONFIG_GLOBAL = "/Users/alien/.claude/agent-env.gitconfig"\n',
        encoding="utf-8",
    )


def test_clean_agent_gitconfig_passes(tmp_path: Path):
    _seed_clean_home(tmp_path)
    checks = doctor.check_agent_gitconfig(home=tmp_path)
    assert all(c.status == "pass" for c in checks), [(c.name, c.status, c.message) for c in checks]


def test_missing_agent_env_gitconfig_fails(tmp_path: Path):
    _seed_clean_home(tmp_path)
    (tmp_path / ".claude" / "agent-env.gitconfig").unlink()
    checks = doctor.check_agent_gitconfig(home=tmp_path)
    by_name = {c.name: c for c in checks}
    assert by_name["global:agent-gitconfig-files"].status == "fail"
    assert "agent-env.gitconfig" in by_name["global:agent-gitconfig-files"].message


def test_human_gitconfig_drift_warns(tmp_path: Path):
    _seed_clean_home(tmp_path)
    with (tmp_path / ".gitconfig").open("a", encoding="utf-8") as fh:
        fh.write("[safe]\n\tdirectory = /tmp/demo\n")
    checks = doctor.check_agent_gitconfig(home=tmp_path)
    by_name = {c.name: c for c in checks}
    assert by_name["global:agent-gitconfig-drift"].status == "warn"
    assert "safe.directory" in by_name["global:agent-gitconfig-drift"].message


def test_agent_gitconfig_drift_warns(tmp_path: Path):
    _seed_clean_home(tmp_path)
    with (tmp_path / ".claude" / "agent-env.gitconfig").open("a", encoding="utf-8") as fh:
        fh.write("[user]\n\temail = drift@example.com\n")
    checks = doctor.check_agent_gitconfig(home=tmp_path)
    by_name = {c.name: c for c in checks}
    assert by_name["global:agent-gitconfig-drift"].status == "warn"
    assert "user.email" in by_name["global:agent-gitconfig-drift"].message


def test_codex_missing_gitconfig_env_warns(tmp_path: Path):
    _seed_clean_home(tmp_path)
    (tmp_path / ".codex" / "config.toml").write_text("[shell_environment_policy]\ninherit = 'core'\n", encoding="utf-8")
    checks = doctor.check_agent_gitconfig(home=tmp_path)
    by_name = {c.name: c for c in checks}
    assert by_name["global:codex-shell-env-gitconfig"].status == "warn"
