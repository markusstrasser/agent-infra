import json
import shutil
from pathlib import Path

import pytest

import autoresearch


def test_patch_signature_normalizes_whitespace_not_constants():
    diff_a = """diff --git a/x.py b/x.py
@@ -1 +1 @@
-value=1
+value = 1
"""
    diff_b = """diff --git a/x.py b/x.py
@@ -9 +9 @@
- value=1
+ value    =    1
"""
    diff_c = """diff --git a/x.py b/x.py
@@ -1 +1 @@
-value=1
+value = 2
"""

    assert autoresearch.patch_signature(diff_a) == autoresearch.patch_signature(diff_b)
    assert autoresearch.patch_signature(diff_a) != autoresearch.patch_signature(diff_c)


def test_resolve_experiment_cwd_maps_nested_config_to_worktree(tmp_path: Path):
    repo = tmp_path / "repo"
    config_dir = repo / "experiments" / "foo"
    worktree = tmp_path / "worktree"
    config_dir.mkdir(parents=True)
    worktree.mkdir()
    config_path = config_dir / "config.json"
    config_path.write_text("{}")

    assert (
        autoresearch.resolve_experiment_cwd(config_path, repo, worktree)
        == worktree / "experiments" / "foo"
    )


def test_archive_parent_selection_mixes_best_failures_and_recent(tmp_path: Path):
    log = autoresearch.ExperimentLog(tmp_path)
    entries = [
        {"experiment_id": 1, "status": "keep", "metric_value": 0.5, "description": "baseline", "node_type": "seed"},
        {"experiment_id": 2, "status": "keep", "metric_value": 0.9, "description": "best", "node_type": "mutation"},
        {"experiment_id": 3, "status": "discard", "metric_value": 0.4, "description": "worse", "node_type": "ablation"},
        {"experiment_id": 4, "status": "holdout_discard", "metric_value": 1.0, "description": "overfit", "node_type": "mutation"},
        {"experiment_id": 5, "status": "crash", "metric_value": None, "description": "crashed", "node_type": "debug"},
        {"experiment_id": 6, "status": "skipped_duplicate", "metric_value": None, "description": "repeat", "node_type": "mutation"},
    ]
    for entry in entries:
        log.log_experiment(entry)
    log.save_patch(2, "diff --git a/x.py b/x.py\n+best\n")
    log.save_patch(4, "diff --git a/x.py b/x.py\n+overfit\n")

    parents = log.select_archive_parents("higher", k=5)
    ids = [p["experiment_id"] for p in parents]

    assert ids[:2] == [2, 1]
    assert 4 in ids
    assert 5 in ids
    assert 6 in ids


def test_build_prompt_includes_node_guidance_and_archive_parent(tmp_path: Path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "target.py").write_text("def score():\n    return 1\n")

    log = autoresearch.ExperimentLog(tmp_path / "run")
    parent = {
        "experiment_id": 7,
        "status": "keep",
        "metric_value": 0.75,
        "description": "tighten evaluator",
        "node_type": "replication",
    }
    log.log_experiment(parent)
    log.save_patch(7, "diff --git a/target.py b/target.py\n+assert stable\n")

    prompt = autoresearch.build_prompt(
        {
            "metric_name": "score",
            "metric_direction": "higher",
            "editable_files": ["target.py"],
            "readonly_context": [],
            "archive_patch_chars": 200,
        },
        worktree,
        log,
        node_type="red_team",
        parent_entries=[parent],
    )

    assert "Current node type: red_team" in prompt
    assert "Add or improve adversarial checks" in prompt
    assert "# Archive Parents" in prompt
    assert "Parent #7 patch" in prompt
    assert "+assert stable" in prompt


def test_node_selection_and_generalization_predicate():
    cfg = {"node_types": ["mutation", "debug", "red_team"]}

    assert autoresearch.select_node_type(cfg, 1, 0) == "mutation"
    assert autoresearch.select_node_type(cfg, 2, 0) == "debug"
    assert autoresearch.select_node_type(cfg, 3, autoresearch.DEFAULT_STALL_THRESHOLD) == "red_team"

    assert autoresearch.generalization_worse(1.0, 2.0, "lower")
    assert not autoresearch.generalization_worse(1.0, 1.2, "lower")
    assert autoresearch.generalization_worse(1.0, 0.4, "higher")
    assert not autoresearch.generalization_worse(1.0, 0.8, "higher")


def routing_fixture(tmp_path):
    source = Path(autoresearch.__file__).parents[1] / "experiments/skill-routing"
    repo = tmp_path / "repo"
    experiment = repo / "experiments/skill-routing"
    experiment.mkdir(parents=True)
    (repo / "schemas").mkdir()
    (repo / "scripts").mkdir()
    shutil.copy(source / "eval.py", experiment)
    common = repo / "scripts/common"
    common.mkdir()
    if (source.parents[1] / "scripts/common/routing_eval.py").exists():
        shutil.copy(source.parents[1] / "scripts/common/routing_eval.py", common)
    (common / "skill_objects.py").write_text(
        "def iter_default_roots(_): return []\n"
        "def collect_skill_objects(_): return []\n"
        "def load_object_content(*args, **kwargs): return {}\n"
    )
    cfg = autoresearch.load_config(source / "config.json")
    for path, prompt in [(repo / "schemas/skill-routing-cases.json", "canonical"),
                         (experiment / "stress_cases.json", "stress")]:
        path.write_text(json.dumps([{"id": prompt, "prompt": prompt, "expected_visible": [prompt]}]))
    private = tmp_path / "private" / "cases.json"
    private.parent.mkdir()
    private.write_text(json.dumps([{"id": "private", "prompt": "unseen", "expected_visible": ["PRIVATE_SENTINEL"]}]))
    # Reproduce the layout selected by the checked-in evaluator on each revision.
    if "holdout_cases.json" in cfg["readonly_context"]:
        shutil.copy(private, experiment / "holdout_cases.json")
    cfg["holdout_path"] = str(private)
    (repo / "scripts/skill-routing.py").write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "lookup = {'canonical': 'canonical', 'stress': 'stress'}\n"
        "def _rank_with_scores(prompt, rows, limit):\n"
        "    return [{'object_id': lookup.get(prompt)}]\n"
        "if __name__ == '__main__':\n"
        "    cases = json.loads(Path(sys.argv[2]).read_text())\n"
        "    print(json.dumps({'cases': [dict(id=c['id'], "
        "passed=lookup.get(c['prompt']) in c['expected_visible']) for c in cases]}))\n"
    )
    return cfg, experiment


def test_private_sentinel_absent_from_prompt_and_visible_cases(tmp_path):
    cfg, experiment = routing_fixture(tmp_path)
    log = autoresearch.ExperimentLog(tmp_path / "run")
    prompt = autoresearch.build_prompt(cfg, experiment, log)
    score, visible = autoresearch.run_eval(experiment, cfg["eval_command"], "accuracy")
    assert "PRIVATE_SENTINEL" not in prompt
    assert "PRIVATE_SENTINEL" not in visible
    assert "num_cases: 2" in visible


def test_lookup_router_scores_private_cases_separately(tmp_path, monkeypatch):
    monkeypatch.setattr(autoresearch, "isolated_command", lambda cmd, cfg, **kw: cmd, raising=False)
    cfg, experiment = routing_fixture(tmp_path)
    score, _ = autoresearch.run_eval(experiment, cfg["eval_command"], "accuracy")
    assert score == 1.0
    assert autoresearch.private_score(cfg, experiment, Path(cfg["holdout_path"]).read_text()) == 0.0


def test_crashed_holdout_leaves_candidate_pending(tmp_path, monkeypatch):
    cfg, experiment = routing_fixture(tmp_path)
    monkeypatch.setattr(autoresearch, "isolated_command", lambda command, config, **kw: command, raising=False)
    cfg.update(holdout_eval_command="if test -e candidate; then echo PRIVATE_FAILURE >&2; exit 7; fi; echo accuracy: 1",
               stress_eval_command=None)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    monkeypatch.setattr(autoresearch, "setup_worktree", lambda *_: worktree)
    monkeypatch.setattr(autoresearch, "resolve_experiment_cwd", lambda *_: experiment)
    monkeypatch.setattr(autoresearch, "run_mutator", lambda *_: ("candidate", 0.0))
    monkeypatch.setattr(autoresearch, "git_has_changes", lambda *_: True)
    monkeypatch.setattr(autoresearch, "git_discard_uncommitted", lambda *_: None)
    monkeypatch.setattr(autoresearch, "git_diff", lambda *_: "+candidate")
    def commit(*_):
        (experiment / "candidate").touch()
        return "candidate"
    monkeypatch.setattr(autoresearch, "git_commit", commit)
    monkeypatch.setattr(autoresearch, "git_amend_message", lambda *_: None)
    resets = []
    monkeypatch.setattr(autoresearch, "git_reset_hard", resets.append)
    autoresearch.run_experiment_loop(cfg, experiment / "config.json", "test", 1)
    log = autoresearch.ExperimentLog(experiment / "runs/test")
    entry, = log.load_all()
    assert entry["status"] == "pending"
    assert resets == [worktree]
    assert log.best_metric("higher") is None
    assert "PRIVATE_FAILURE" not in log.jsonl_path.read_text()


@pytest.mark.parametrize(("direction", "incumbent", "candidate", "ratio", "expected"), [
    ("higher", 0.9, 0.8, 1.0, "holdout_discard"),
    ("higher", 0.8, 0.8, 1.0, "keep"),
    ("higher", 0.9, 0.8, 1.5, "keep"),
    ("lower", 0.0, -0.1, 1.0, "keep"),
    ("lower", -1.0, -0.5, 1.0, "holdout_discard"),
    ("lower", None, 0.0, 1.0, "pending"),
])
def test_holdout_compares_with_incumbent(direction, incumbent, candidate, ratio, expected):
    cfg = {"metric_direction": direction, "holdout_tolerance_ratio": ratio}
    assert autoresearch.holdout_decision(cfg, incumbent, candidate) == expected


def test_private_directory_excluded_from_all_prompt_inputs(tmp_path):
    cfg, experiment = routing_fixture(tmp_path)
    secret = Path(cfg["holdout_path"])
    link = experiment / "LEARNINGS.md"
    link.symlink_to(secret)
    cfg.update(program_md=str(secret), readonly_context=[str(link)], editable_files=[str(secret)])
    prompt = autoresearch.build_prompt(cfg, experiment, autoresearch.ExperimentLog(tmp_path / "run"))
    assert "PRIVATE_SENTINEL" not in prompt


def test_private_grader_filesystem_boundary(tmp_path):
    import subprocess
    import sys

    cfg, _ = routing_fixture(tmp_path)
    secret = cfg["holdout_path"]
    def run(command, grading=False):
        args = autoresearch.isolated_command(command, cfg, grading=grading)
        return subprocess.run(args, capture_output=True, text=True)
    try:
        probe = run(["/bin/echo", "ready"])
    except FileNotFoundError:
        pytest.skip("sandbox executable unavailable")
    if "operation not permitted" in probe.stderr.lower():
        pytest.skip("host denies nested sandbox creation")
    assert probe.stdout.strip() == "ready", probe.stderr
    assert run(["/bin/cat", secret]).returncode != 0
    output = tmp_path / "mutator-log"
    writer = run([sys.executable, "-c", "import sys; open(sys.argv[1], 'w').write('leak')", str(output)],
                 grading=True)
    assert writer.returncode != 0
    assert not output.exists()


def _fake_claude(monkeypatch, stdout=None, timeout=False):
    import subprocess

    def run(*args, **kwargs):
        if timeout:
            raise subprocess.TimeoutExpired(cmd="claude", timeout=kwargs.get("timeout"))
        return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(autoresearch.subprocess, "run", run)


def test_mutator_turn_cap_is_recorded_as_capped(monkeypatch, tmp_path):
    result = [{"type": "result", "subtype": "error_max_turns", "is_error": True,
               "total_cost_usd": 0.4, "result": ""}]
    _fake_claude(monkeypatch, stdout=json.dumps(result))
    description, cost = autoresearch._run_mutator_claude({"max_turns": 7}, tmp_path, "p")
    assert description == "CAPPED: hit --max-turns 7" and cost == 0.4


def test_mutator_other_errors_stay_errors(monkeypatch, tmp_path):
    result = [{"type": "result", "subtype": "error_during_execution", "is_error": True,
               "total_cost_usd": 0.1, "result": "boom"}]
    _fake_claude(monkeypatch, stdout=json.dumps(result))
    assert autoresearch._run_mutator_claude({}, tmp_path, "p")[0] == "ERROR: boom"


def test_mutator_timeout_names_the_configured_limit(monkeypatch, tmp_path):
    _fake_claude(monkeypatch, timeout=True)
    assert autoresearch._run_mutator_claude({"mutator_timeout": 42}, tmp_path, "p")[0] == "TIMEOUT: mutator took >42s"


def _fake_claude_writing_problem(monkeypatch, tmp_path, problem_text):
    import subprocess
    posts = []
    result = [{"type": "result", "total_cost_usd": 0.0, "result": "done"}]

    def run(cmd, *args, **kwargs):
        if "--post" in cmd:
            posts.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if problem_text is not None:
            (tmp_path / ".autoresearch-problem.txt").write_text(problem_text)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(result), stderr="")

    monkeypatch.setattr(autoresearch.subprocess, "run", run)
    return posts


def test_mutator_problem_file_posted_once_and_removed(monkeypatch, tmp_path):
    posts = _fake_claude_writing_problem(monkeypatch, tmp_path, "eval script missing")
    autoresearch._run_mutator_claude({}, tmp_path, "p")
    assert len(posts) == 1
    cmd = posts[0]
    assert "eval script missing" in cmd[cmd.index("--post") + 1]
    assert cmd[cmd.index("--from") + 1] == "autoresearch"
    assert not (tmp_path / ".autoresearch-problem.txt").exists()


def test_mutator_no_problem_file_no_post(monkeypatch, tmp_path):
    posts = _fake_claude_writing_problem(monkeypatch, tmp_path, None)
    autoresearch._run_mutator_claude({}, tmp_path, "p")
    assert posts == []
