"""Unit tests for scripts/repo_truth.py — positive and negative controls."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import repo_truth as rt


def _git(repo: Path, *args: str, env_extra: dict[str, str] | None = None) -> str:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Test User")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test User")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return proc.stdout.strip()


def _commit_at(repo: Path, msg: str, dt: datetime) -> str:
    iso = dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    _git(repo, "add", "-A")
    _git(
        repo,
        "commit",
        "-m",
        msg,
        env_extra={"GIT_AUTHOR_DATE": iso, "GIT_COMMITTER_DATE": iso},
    )
    return _git(repo, "rev-parse", "HEAD")


def _make_temp_repo(tmp_path: Path, name: str = "demo-repo") -> tuple[Path, datetime]:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    now = datetime.now(UTC).replace(microsecond=0)

    # Base commit outside the 48h window (5 days ago)
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    _commit_at(repo, "initial commit", now - timedelta(days=5))
    return repo, now


def test_net_loc_and_shadow_modules_positive_and_negative_controls(tmp_path: Path):
    repo, now = _make_temp_repo(tmp_path)

    # Commit 1 (24h ago): add wired module + unwired shadow module + test-only referenced module + test file + docs file
    (repo / "src" / "wired_helper.py").write_text("def helper():\n    return 42\n", encoding="utf-8")
    (repo / "src" / "shadow_orphan.py").write_text(
        "def unused_a():\n    return 1\n\ndef unused_b():\n    return 2\n",
        encoding="utf-8",
    )
    (repo / "src" / "only_tested_orphan.py").write_text("X = 1\nY = 2\nZ = 3\n", encoding="utf-8")
    (repo / "src" / "app.py").write_text(
        "from src.wired_helper import helper\n\ndef main():\n    return helper()\n",
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_only_tested_orphan.py").write_text(
        "import only_tested_orphan\nassert only_tested_orphan.X == 1\n",
        encoding="utf-8",
    )
    (repo / "docs").mkdir()
    (repo / "docs" / "notes.md").write_text(
        "Mentioning shadow_orphan in docs does not wire it.\n",
        encoding="utf-8",
    )
    (repo / "scratch").mkdir()
    (repo / "scratch" / "probe.py").write_text("print('scratch')\n", encoding="utf-8")
    _commit_at(repo, "add modules", now - timedelta(hours=24))

    # Commit 2 (2h ago): shrink a tracked root file to test negative net LOC & sorting
    (repo / "big_old.txt").write_text("\n".join(f"line {i}" for i in range(20)) + "\n", encoding="utf-8")
    _commit_at(repo, "add root file", now - timedelta(hours=6))
    (repo / "big_old.txt").write_text("one\n", encoding="utf-8")
    _commit_at(repo, "trim root file", now - timedelta(hours=2))

    data = rt.collect_repo_truth(
        repo,
        since="48h",
        test_health_path=tmp_path / "missing-health.jsonl",
        agy_worktrees_dir=tmp_path / "missing-agy-wt",
    )

    # 1. Net LOC checks
    loc = data["net_loc"]
    assert loc["commits"] == 3
    by_dir = {row["dir"]: row for row in loc["by_dir"]}
    assert by_dir["src"]["net"] > 0
    assert by_dir["tests"]["ins"] == 2
    # Sorted by abs(net) descending
    abs_nets = [abs(r["net"]) for r in loc["by_dir"]]
    assert abs_nets == sorted(abs_nets, reverse=True)

    # 2. Shadow / unwired module positive + negative controls
    shadow = data["shadow_modules"]
    unwired_paths = {f["path"] for f in shadow["files"]}
    # Positive controls: unwired modules (even if mentioned in docs or tests) are detected
    assert "src/shadow_orphan.py" in unwired_paths
    assert "src/only_tested_orphan.py" in unwired_paths
    # Negative controls: wired module, tests/, docs/, scratch/ are excluded
    assert "src/wired_helper.py" not in unwired_paths
    assert "tests/test_only_tested_orphan.py" not in unwired_paths
    assert "scratch/probe.py" not in unwired_paths
    assert shadow["count"] == 2
    assert shadow["total_loc"] == 8  # 5 + 3 lines
    assert shadow["top_files"][0]["path"] == "src/shadow_orphan.py"

    # 3. Suite lag falls back to untracked when no file/entries exist
    assert data["suite_lag"]["status"] == "untracked"
    assert data["suite_lag"]["commits_since_green"] is None


def test_suite_lag_tracks_commits_since_green_and_latest_failure(tmp_path: Path):
    repo, now = _make_temp_repo(tmp_path, name="alpha-repo")
    t_green = now - timedelta(hours=10)
    t_c1 = now - timedelta(hours=5)
    t_fail = now - timedelta(hours=3)
    t_c2 = now - timedelta(hours=1)

    (repo / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
    _commit_at(repo, "before green", t_green - timedelta(hours=1))

    (repo / "src" / "b.py").write_text("B = 1\n", encoding="utf-8")
    _commit_at(repo, "after green 1", t_c1)

    (repo / "src" / "c.py").write_text("C = 1\n", encoding="utf-8")
    _commit_at(repo, "after green 2", t_c2)

    health = tmp_path / "test-health.jsonl"
    health.write_text(
        "\n".join([
            json.dumps({
                "repo": "other-repo",
                "ts": (now - timedelta(minutes=5)).isoformat(),
                "outcome": "passed",
                "exit_code": 0,
                "counts": {"passed": 10},
            }),
            json.dumps({
                "repo": "alpha-repo",
                "ts": t_green.isoformat(),
                "outcome": "passed",
                "exit_code": 0,
                "counts": {"passed": 42},
                "failed_nodeids": [],
            }),
            json.dumps({
                "repo": "alpha-repo",
                "ts": t_fail.isoformat(),
                "outcome": "failed",
                "exit_code": 1,
                "counts": {"passed": 40, "failed": 2},
                "failed_nodeids": ["tests/test_x.py::test_a", "tests/test_x.py::test_b"],
            }),
        ]) + "\n",
        encoding="utf-8",
    )

    suite = rt.collect_suite_lag(repo, test_health_path=health)
    assert suite["status"] == "tracked"
    assert suite["commits_since_green"] == 2
    assert suite["last_green_ts"] == t_green.isoformat()
    assert suite["latest_outcome"] == "failed"
    assert suite["latest_failed_count"] == 2


def test_worktree_footprint_counts_claude_and_matching_agy_only(tmp_path: Path):
    repo, _now = _make_temp_repo(tmp_path, name="target-repo")
    # .claude/worktrees with one real dir + one stray file (.DS_Store)
    claude_wt = repo / ".claude" / "worktrees"
    (claude_wt / "wt-one").mkdir(parents=True)
    (claude_wt / "wt-one" / "blob.bin").write_bytes(b"x" * 16_384)
    (claude_wt / ".DS_Store").write_bytes(b"ignore")

    # agy worktrees root: one matching via .git gitdir, one pointing to a different repo
    agy_root = tmp_path / "agy-worktrees"
    match_wt = agy_root / "sess-1111" / "swarm-worker-a"
    match_wt.mkdir(parents=True)
    (match_wt / ".git").write_text(
        f"gitdir: {repo.resolve()}/.git/worktrees/swarm-worker-a\n",
        encoding="utf-8",
    )
    (match_wt / "payload.bin").write_bytes(b"y" * 32_768)

    other_wt = agy_root / "sess-2222" / "swarm-worker-b"
    other_wt.mkdir(parents=True)
    (other_wt / ".git").write_text(
        f"gitdir: {tmp_path.resolve()}/unrelated-repo/.git/worktrees/swarm-worker-b\n",
        encoding="utf-8",
    )
    (other_wt / "payload.bin").write_bytes(b"z" * 65_536)

    wt = rt.collect_worktree_footprint(repo, agy_worktrees_dir=agy_root)
    assert wt["count"] == 2
    assert wt["claude_count"] == 1
    assert wt["agy_count"] == 1
    assert wt["total_kb"] > 0
    names = {e["name"] for e in wt["entries"]}
    assert names == {"wt-one", "swarm-worker-a"}


def test_since_commit_ref_and_short_digest_contract(tmp_path: Path):
    repo, now = _make_temp_repo(tmp_path, name="ref-repo")
    base_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "src" / "new_mod.py").write_text("VALUE = 123\n", encoding="utf-8")
    _commit_at(repo, "add new_mod", now - timedelta(days=10))  # older than 48h, caught via ref

    data = rt.collect_repo_truth(
        repo,
        since=base_sha,
        test_health_path=tmp_path / "none.jsonl",
        agy_worktrees_dir=tmp_path / "none-wt",
    )
    assert data["net_loc"]["commits"] == 1
    assert data["shadow_modules"]["count"] == 1

    digest = rt.short_digest(
        repo,
        since=base_sha,
        test_health_path=tmp_path / "none.jsonl",
        agy_worktrees_dir=tmp_path / "none-wt",
    )
    lines = digest.splitlines()
    assert 1 <= len(lines) <= 6
    assert "ref-repo" in lines[0]
    assert "src/new_mod.py" in digest

    # Fail-open on non-git directory and missing path
    non_git = tmp_path / "plain-dir"
    non_git.mkdir()
    assert rt.short_digest(non_git) == ""
    assert rt.short_digest(tmp_path / "does-not-exist") == ""


def test_cli_json_and_short_modes(tmp_path: Path, capsys):
    repo, now = _make_temp_repo(tmp_path, name="cli-repo")
    (repo / "src" / "dead.ts").write_text("export const x = 1;\n", encoding="utf-8")
    _commit_at(repo, "add dead.ts", now - timedelta(hours=1))

    rc = rt.main(["--repo", str(repo), "--since", "48h", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "repo.truth.v1"
    assert payload["repo"] == "cli-repo"
    assert payload["shadow_modules"]["count"] == 1

    rc = rt.main(["--repo", str(repo), "--since", "48h", "--short"])
    assert rc == 0
    out_lines = capsys.readouterr().out.strip().splitlines()
    assert 1 <= len(out_lines) <= 6
    assert "cli-repo" in out_lines[0]

    # Invalid repo exits non-zero cleanly
    rc = rt.main(["--repo", str(tmp_path / "nope"), "--since", "48h"])
    assert rc == 2


def test_unsized_worktree_timeout_surfaces_lower_bound_marker(tmp_path: Path, monkeypatch):
    """When du -sk times out (returns None), reports must mark ≥X (N unsized) instead of silently under-reporting."""
    repo, _now = _make_temp_repo(tmp_path, name="wt-timeout")
    wt1 = repo / ".claude" / "worktrees" / "fast-wt"
    wt2 = repo / ".claude" / "worktrees" / "huge-wt"
    wt1.mkdir(parents=True)
    wt2.mkdir(parents=True)

    def fake_du(path: Path, *, timeout: float = 4.0) -> int | None:
        return None if path.name == "huge-wt" else 2048

    monkeypatch.setattr(rt, "_du_kb", fake_du)
    data = rt.collect_repo_truth(
        repo,
        since="48h",
        test_health_path=tmp_path / "none.jsonl",
        agy_worktrees_dir=tmp_path / "none-agy",
    )
    wt = data["worktrees"]
    assert wt["count"] == 2
    assert wt["unsized_count"] == 1
    assert wt["total_kb"] == 2048
    short = rt.format_short_digest(data)
    full = rt.format_report(data)
    assert "≥2.0MB (1 unsized)" in short
    assert "≥2.0MB (1 unsized)" in full

