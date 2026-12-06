#!/usr/bin/env python3
"""Claude Code infrastructure health checker.

Checks hooks, settings, skills, MCP, memory, git state, and symlinks
across all configured projects. Structured pass/warn/fail output.

Usage: uv run python3 scripts/doctor.py [--project PROJECT] [--json]
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import PROJECT_ROOTS

# --- Configuration ---

PROJECTS_DIR = Path.home() / "Projects"
PROJECTS = list(PROJECT_ROOTS.keys())
from common.paths import CLAUDE_DIR
from common.db import open_db_ro

GLOBAL_SETTINGS = CLAUDE_DIR / "settings.json"
GLOBAL_CLAUDE_MD = CLAUDE_DIR / "CLAUDE.md"
MEMORY_WARN_LINES = 180
MEMORY_MAX_LINES = 200
# Claude Code reads MEMORY.md up to 200 lines and 25,000 bytes; its memory hook warns past
# 70% of the byte limit ("approaching the 24.4KB read limit", 2026-10-22).
MEMORY_WARN_BYTES = 17_500
MEMORY_MAX_BYTES = 25_000


class Check:
    """Single health check result."""

    def __init__(self, name: str, scope: str):
        self.name = name
        self.scope = scope
        self.status = "pass"  # pass, warn, fail
        self.message = ""

    def warn(self, msg: str):
        self.status = "warn"
        self.message = msg
        return self

    def fail(self, msg: str):
        self.status = "fail"
        self.message = msg
        return self

    def ok(self, msg: str = ""):
        self.status = "pass"
        self.message = msg
        return self


def run(cmd: list[str], cwd: str | None = None, timeout: int = 5) -> str | None:
    """Run a command, return stdout or None on failure."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


# --- Check Functions ---


def check_settings_json(path: Path, scope: str) -> list[Check]:
    """Validate a settings.json file."""
    c = Check("settings.json", scope)
    if not path.exists():
        return [c.warn("No settings.json")]
    try:
        with open(path) as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        return [c.fail(f"Invalid JSON: {e}")]

    checks = [c.ok(f"{len(data.get('hooks', {}))} hook events")]

    # $CLAUDE_PROJECT_DIR is expanded by Claude/Codex at hook execution time.
    # For the global settings file (scope == "global") it's not bound to one
    # project, so skip path checks for those entries rather than reporting
    # bogus misses against meta's directory.
    project_dir = path.parent.parent if scope != "global" else None

    def resolve(token: str, base: Path | None = None) -> Path | None:
        if scope == "global" and "$CLAUDE_PROJECT_DIR" in token:
            return None
        # Strip surrounding quotes some hooks use to handle paths with spaces
        token = token.strip("'\"")
        if project_dir is not None:
            token = token.replace("$CLAUDE_PROJECT_DIR", str(project_dir))
        p = Path(os.path.expandvars(token)).expanduser()
        # Relative hook paths (.claude/hooks/foo.sh) resolve relative to the
        # base directory — usually the project dir (cwd Claude/Codex runs hooks
        # under), but `uv run --directory X` overrides this.
        resolve_base = base if base is not None else project_dir
        if not p.is_absolute() and resolve_base is not None:
            p = resolve_base / p
        return p

    # Validate hook command paths exist
    for event, hook_groups in data.get("hooks", {}).items():
        for group in hook_groups:
            for hook in group.get("hooks", []):
                if hook.get("type") != "command":
                    continue
                cmd = hook.get("command", "")
                # Use shlex so we don't pull tokens out of quoted strings
                # (e.g. error messages that mention ".sh/.py" or paths
                # embedded in `python3 -c '...'` blocks).
                try:
                    parts = shlex.split(cmd, posix=True)
                except ValueError:
                    parts = cmd.split()
                # `uv run --directory X script.py` resolves script.py against X,
                # not the project dir. Honor that here so the script check
                # doesn't false-positive cross-project hooks.
                resolve_base = project_dir
                for i, p in enumerate(parts):
                    if p == "--directory" and i + 1 < len(parts):
                        resolve_base = Path(os.path.expandvars(parts[i + 1])).expanduser()
                        break
                # Hooks often define their own shell vars inline
                # (`PROJECT_ROOT=${CLAUDE_PROJECT_DIR:-$PWD}; "$PROJECT_ROOT/x.sh"`).
                # expandvars() can't see those, so the token stays literal and the
                # path check false-positives. Bind them here before resolving.
                inline_vars: dict[str, str] = {}
                for p in parts:
                    m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", p)
                    if not m:
                        break  # assignments only lead the command
                    # shlex keeps the statement separator glued to the assignment
                    # (`VAR=x;`), which would otherwise land inside the path.
                    name, val = m.group(1), m.group(2).rstrip(";&|")
                    if project_dir is not None:
                        val = re.sub(
                            r"\$\{CLAUDE_PROJECT_DIR(:-[^}]*)?\}|\$CLAUDE_PROJECT_DIR",
                            str(project_dir),
                            val,
                        )
                    inline_vars[name] = os.path.expandvars(val)

                def bind_inline(token: str) -> str:
                    for name, val in inline_vars.items():
                        token = token.replace(f"${{{name}}}", val).replace(f"${name}", val)
                    return token

                # Find the script file — may be the command itself or an argument to bash/python3
                script_token = next((p for p in parts if p.endswith((".sh", ".py"))), None)
                # `python3 x.py` / `bash x.sh` / `uv run python3 x.py` never need the
                # executable bit — only a script run as the command itself does.
                runner = (
                    [p for p in parts[: parts.index(script_token)] if "=" not in p]
                    if script_token else []
                )
                interpreted = any(
                    os.path.basename(p) in {"python", "python3", "bash", "sh", "zsh", "node"}
                    for p in runner
                )
                if script_token:
                    script_token = bind_inline(script_token)
                if script_token:
                    script = resolve(script_token, resolve_base)
                elif parts and (parts[0].startswith(("/", "~", "$"))):
                    script = resolve(parts[0], resolve_base)
                else:
                    script = None
                if script is not None:
                    hc = Check(f"hook:{event}:{script.name}", scope)
                    if not script.exists():
                        checks.append(hc.fail(f"Script missing: {script}"))
                    elif not interpreted and not os.access(script, os.X_OK):
                        checks.append(hc.fail(f"Not executable: {script}"))
                    else:
                        checks.append(hc.ok())

    return checks


def check_skill_symlinks(project_dir: Path) -> list[Check]:
    """Check for broken skill symlinks."""
    skills_dir = project_dir / ".claude" / "skills"
    if not skills_dir.exists():
        return []

    checks = []
    for entry in skills_dir.iterdir():
        if entry.is_symlink():
            c = Check(f"skill:{entry.name}", project_dir.name)
            if not entry.exists():  # broken symlink
                checks.append(c.fail(f"Broken symlink → {os.readlink(entry)}"))
            else:
                checks.append(c.ok())
    return checks


def check_skill_frontmatter(project_dir: Path) -> list[Check]:
    """Validate SKILL.md files have required frontmatter fields."""
    skills_dir = project_dir / ".claude" / "skills"
    if not skills_dir.exists():
        return []

    checks = []
    for skill_dir in skills_dir.iterdir():
        if not skill_dir.is_dir():
            continue
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.exists():
            # Check if it's a symlinked SKILL.md directly
            if skill_dir.is_symlink():
                continue
            c = Check(f"frontmatter:{skill_dir.name}", project_dir.name)
            checks.append(c.warn("No SKILL.md"))
            continue

        c = Check(f"frontmatter:{skill_dir.name}", project_dir.name)
        try:
            content = skill_md.read_text()
            # Check for frontmatter delimiter
            if not content.startswith("---"):
                checks.append(c.warn("Missing frontmatter"))
                continue
            # Extract frontmatter
            parts = content.split("---", 2)
            if len(parts) < 3:
                checks.append(c.warn("Malformed frontmatter"))
                continue
            # Basic field check
            fm = parts[1]
            required = ["name"]
            missing = [f for f in required if f"{f}:" not in fm]
            if missing:
                checks.append(c.warn(f"Missing fields: {', '.join(missing)}"))
            else:
                checks.append(c.ok())
        except Exception as e:
            checks.append(c.fail(f"Read error: {e}"))

    return checks


# Claude Code re-injects a path-scoped rule whenever a matching file is touched and again
# after every compaction, and re-attaches each invoked skill after compaction, cut at 20,000
# chars. Measured 2026-10-12..26: genomics code-pitfalls.md (21K) reloaded 233x = 5.0M chars;
# the modal skill (18.5K) 165x = 3.1M.
RULE_SCOPED_MAX = 6_000
RULE_ALWAYS_MAX = 8_000
SKILL_MAX = 8_000
SKILL_REATTACH_CAP = 20_000


def _has_paths_frontmatter(text: str) -> bool:
    if not text.startswith("---"):
        return False
    fm = text.split("---", 2)[1] if text.count("---") >= 2 else ""
    return bool(re.search(r"^(paths|globs):", fm, re.M))


def check_context_load_size(rules_dir: Path, scope: str, skills_dir: Path | None = None) -> list[Check]:
    """Warn on rules and skills big enough to tax every reload; see the constants above."""
    over: list[str] = []
    if rules_dir.is_dir():
        for f in sorted(rules_dir.glob("*.md")):
            n = len(f.read_text(errors="replace"))
            scoped = _has_paths_frontmatter(f.read_text(errors="replace"))
            if n > (RULE_SCOPED_MAX if scoped else RULE_ALWAYS_MAX):
                over.append(f"rules/{f.name} {n // 1000}K ({'path-scoped' if scoped else 'always'})")
    if skills_dir and skills_dir.is_dir():
        for f in sorted(skills_dir.glob("*/SKILL.md")):
            n = len(f.read_text(errors="replace"))
            if n > SKILL_MAX:
                cut = ", TRUNCATED on re-attach" if n > SKILL_REATTACH_CAP else ""
                over.append(f"{f.parent.name}/SKILL.md {n // 1000}K{cut}")
    c = Check("context-load-size", scope)
    if not over:
        return [c.ok()]
    return [c.warn(f"{len(over)} over budget (rule {RULE_SCOPED_MAX // 1000}K scoped/"
                   f"{RULE_ALWAYS_MAX // 1000}K always, skill {SKILL_MAX // 1000}K): " + "; ".join(over))]


def check_codex_tier() -> list[Check]:
    """Headless codex stays at the Standard tier: `codex` on PATH is codex-tier-shim, and no headless run left it.
    On 2026-11-04 config.toml's Ultrafast (6x Standard) spent the $500 API credit through agents' runs."""
    c = Check("codex-tier", "global")
    found = shutil.which("codex")
    if found is None:
        return [c.ok("no codex on PATH")]
    if Path(found).resolve().name != "codex-tier-shim":
        return [c.fail(f"{found} is not codex-tier-shim: headless runs inherit config.toml's service_tier")]
    try:
        audit = subprocess.run([str(Path.home() / "Projects/skills/bin/codex-tier-audit")], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        return [c.warn(f"codex-tier-audit did not run: {error}")]
    if audit.returncode != 0:
        return [c.fail(audit.stdout.strip()[:400] or audit.stderr.strip()[:400])]
    return [c.ok(audit.stdout.strip())]


def check_headless_pins() -> list[Check]:
    """Every headless `claude -p` / `codex exec` the harness starts, and every agent definition, names its model and
    effort (a resume: its effort).
    Left out, they come from what an interactive session last saved: on 2026-11-11 a bare headless Fable call ran at
    the xhigh a `/effort` had saved, and on 2026-11-04 a saved Ultrafast tier billed headless Codex runs at 6x."""
    c = Check("headless-pins", "global")
    try:
        import headless_pin_audit
        files, problems = headless_pin_audit.audit(headless_pin_audit.DEFAULT_ROOTS, headless_pin_audit.AGENT_DIRS)
    except Exception as error:  # a broken audit must not read as a clean one
        return [c.warn(f"headless_pin_audit did not run: {error}")]
    if problems:
        home = str(Path.home())
        return [c.fail(f"{len(problems)} launch(es) inherit a saved default: " + "; ".join(p.replace(home, "~") for p in problems[:8]))]
    return [c.ok(f"{files} files, every headless launch and agent definition names its model and effort")]


def dead_mcp_matcher_entries(matcher: str) -> list[str]:
    """Entries of a hook matcher that name an MCP server with no tool, in a matcher Claude Code reads as exact names.

    A matcher made only of letters, digits, `_`, `-`, spaces, `,` and `|` is a list of exact tool names, so
    `mcp__exa` matches no tool. `mcp__exa__.*` makes the matcher a regex and matches the server's tools."""
    if not matcher or not re.fullmatch(r"[A-Za-z0-9_\-, |]*", matcher):
        return []
    entries = [entry.strip() for entry in re.split(r"[|,]", matcher)]
    return [entry for entry in entries if entry.startswith("mcp__") and "__" not in entry[len("mcp__"):]]


def check_hook_matchers(settings_paths: list[Path] | None = None) -> list[Check]:
    """No hook matcher names a bare MCP server prefix.

    Until 2026-11-23 the global search-hook group (research-skill gate, search-burst, consensus-search), intel's
    backtest guard and personal's epistemics reminder were wired this way and ran on WebSearch/WebFetch only."""
    c = Check("hook-matchers", "global")
    if settings_paths is None:
        settings_paths = [GLOBAL_SETTINGS, *sorted(PROJECTS_DIR.glob("*/.claude/settings.json"))]
    dead: list[str] = []
    seen = 0
    for path in settings_paths:
        try:
            hooks = json.loads(path.read_text()).get("hooks") or {}
        except (OSError, json.JSONDecodeError):
            continue
        for event, groups in hooks.items():
            for group in groups if isinstance(groups, list) else []:
                seen += 1
                for entry in dead_mcp_matcher_entries(str(group.get("matcher") or "")):
                    dead.append(f"{str(path).replace(str(Path.home()), '~')} {event}: {entry}")
    if dead:
        return [c.fail(f"{len(dead)} matcher entr(ies) match no tool (write mcp__<server>__.*): " + "; ".join(dead[:8]))]
    return [c.ok(f"{seen} hook groups, no bare MCP server prefix in an exact-name matcher")]


def check_memory_health() -> list[Check]:
    """Check MEMORY.md sizes across projects."""
    checks = []
    memory_base = CLAUDE_DIR / "projects"
    if not memory_base.exists():
        return []

    for proj_dir in memory_base.iterdir():
        if not proj_dir.is_dir():
            continue
        memory_dir = proj_dir / "memory"
        if not memory_dir.exists():
            continue
        if any(memory_dir.glob("_MOVED_*.md")):
            continue
        memory_md = memory_dir / "MEMORY.md"
        if not memory_md.exists():
            continue

        # Extract project name from path
        proj_name = proj_dir.name.split("-")[-1] if "-" in proj_dir.name else proj_dir.name
        c = Check(f"memory:{proj_name}", "global")
        text = memory_md.read_bytes()
        lines = text.count(b"\n")
        size = f"{lines} lines, {len(text):,} bytes"
        if lines > MEMORY_MAX_LINES or len(text) > MEMORY_MAX_BYTES:
            checks.append(c.fail(f"{size} (max {MEMORY_MAX_LINES} lines / {MEMORY_MAX_BYTES:,} bytes, will be truncated)"))
        elif lines > MEMORY_WARN_LINES or len(text) > MEMORY_WARN_BYTES:
            checks.append(c.warn(f"{size} (warn at {MEMORY_WARN_LINES} lines / {MEMORY_WARN_BYTES:,} bytes)"))
        else:
            checks.append(c.ok(size))

    return checks


def check_test_health() -> list[Check]:
    """Surface the latest per-repo test-suite outcome (scripts/test_health.py).

    A suite that did NOT complete (crash / collection-abort / timeout) is a
    FAIL: it produces no regression verdict, so drift accumulates invisibly.
    A stale sentinel (>2 days) is itself a blind spot → warn."""
    log = CLAUDE_DIR / "test-health.jsonl"
    if not log.exists():
        return [Check("test-health", "global").warn("never run — `just test-health`")]
    latest: dict[str, dict] = {}
    try:
        for line in log.read_text().splitlines():
            if line.strip():
                rec = json.loads(line)
                latest[rec["repo"]] = rec  # append-ordered → last wins
    except (json.JSONDecodeError, OSError, KeyError):
        return [Check("test-health", "global").warn("unreadable test-health.jsonl")]

    # The log is append-only (belief history is calibration data — never rewrite it),
    # so a retired suite's last record stays "latest" forever and reports as a live
    # failure. Report only suites test_health.py still monitors. Fail open: if the
    # import breaks, surface everything rather than silently hiding a real failure.
    try:
        from test_health import SUITES

        monitored = {s.repo for s in SUITES}
        latest = {r: rec for r, rec in latest.items() if r in monitored}
    except Exception:
        pass

    checks: list[Check] = []
    newest = ""
    for repo, rec in sorted(latest.items()):
        newest = max(newest, rec.get("ts", ""))
        c = Check(f"test-health:{repo}", "global")
        counts = rec.get("counts", {})
        if not rec.get("completed"):
            checks.append(c.fail(f"suite did NOT complete: {rec.get('outcome', '?')}"))
        elif rec.get("regressed"):
            # got worse since last run — escalate above chronic-but-stable failures
            checks.append(c.fail(f"regressed: {rec.get('regression_note', '?')}"))
        elif counts.get("failed") or counts.get("errors"):
            checks.append(
                c.warn(
                    f"{counts.get('failed', 0)} failed, {counts.get('errors', 0)} errors (stable)"
                )
            )
        else:
            checks.append(c.ok(f"{counts.get('passed', 0)} passed"))

    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(newest)
        if age > timedelta(days=2):
            checks.append(
                Check("test-health:freshness", "global").warn(
                    f"last run {age.days}d ago — sentinel may not be running"
                )
            )
    except (ValueError, TypeError):
        pass
    return checks


def check_git_state(project_dir: Path) -> list[Check]:
    """Check git repository health."""
    c = Check("git", project_dir.name)
    if not (project_dir / ".git").exists():
        return [c.warn("Not a git repo")]

    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(project_dir))
    if branch is None:
        return [c.fail("git rev-parse failed")]

    checks = [c.ok(f"branch={branch}")]

    # Check for uncommitted changes
    status = run(["git", "status", "--porcelain"], cwd=str(project_dir))
    if status:
        line_count = len(status.strip().split("\n"))
        sc = Check("git:uncommitted", project_dir.name)
        checks.append(sc.warn(f"{line_count} uncommitted changes"))

    return checks


def check_mcp(project_dir: Path) -> list[Check]:
    """Check MCP configuration exists and is valid JSON."""
    mcp_path = project_dir / ".mcp.json"
    c = Check("mcp", project_dir.name)
    if not mcp_path.exists():
        return [c.warn("No .mcp.json")]
    try:
        with open(mcp_path) as f:
            data = json.load(f)
        servers = data.get("mcpServers", {})
        return [c.ok(f"{len(servers)} servers configured")]
    except json.JSONDecodeError as e:
        return [c.fail(f"Invalid JSON: {e}")]


def check_stale_agents() -> list[Check]:
    """Check for subagent JSONL files with no matching process (crashed agents)."""
    checks = []
    projects_dir = CLAUDE_DIR / "projects"
    if not projects_dir.exists():
        return checks

    stale_threshold = 30 * 60  # 30 minutes
    max_age = 2 * 60 * 60  # only check last 2 hours (older = completed, not crashed)
    now = time.time()

    for subagents_dir in projects_dir.glob("*/*/subagents"):
        for jsonl in subagents_dir.glob("agent-*.jsonl"):
            age = now - jsonl.stat().st_mtime
            if age < stale_threshold or age > max_age:
                continue
            # Extract agent ID, check if any claude process references it
            agent_id = jsonl.stem.replace("agent-", "")
            try:
                ps = subprocess.run(["pgrep", "-f", agent_id], capture_output=True, timeout=5)
                has_process = ps.returncode == 0
            except Exception:
                has_process = True  # fail open — don't report if pgrep fails

            if not has_process:
                c = Check("stale-agent", agent_id[:12])
                age_min = int(age / 60)
                c.warn(f"No process found, last write {age_min}m ago: {jsonl.name}")
                checks.append(c)

    if not checks:
        c = Check("stale-agents", "global")
        checks.append(c.ok("No stale agents"))
    return checks


def check_gitignore(project_dir: Path) -> list[Check]:
    """Check that .claude/ artifacts are gitignored."""
    c = Check("gitignore:.claude", project_dir.name)
    gitignore = project_dir / ".gitignore"
    if not gitignore.exists():
        return [c.warn("No .gitignore")]
    content = gitignore.read_text()
    if ".claude/" in content or ".claude" in content:
        return [c.ok()]
    # Check if plans dir would be committed
    plans = project_dir / ".claude" / "plans"
    if plans.exists():
        return [c.warn(".claude/plans/ exists but .claude not in .gitignore")]
    return [c.ok("No .claude artifacts to ignore")]


def check_codebase_map_gitignore(project_dir: Path) -> list[Check]:
    """Mapped repos must gitignore generated codebase-map outputs."""
    from codebase_map_config import assert_maps_gitignored, config_for_repo

    cfg = config_for_repo(project_dir)
    if not cfg:
        return []
    c = Check("gitignore:codebase-map", cfg.name)
    try:
        assert_maps_gitignored(cfg)
    except RuntimeError as exc:
        return [c.fail(str(exc))]
    return [c.ok("generated map outputs gitignored + untracked")]


def check_launchd_script_integrity() -> list[Check]:
    """A loaded launchd job whose ProgramArguments script was deleted.

    This is the LEADING orphan signal — distinct from a non-zero last_exit
    (lagging: the job must fire and fail first). A consolidation that deletes a
    wrapper .sh but leaves the plist loaded makes the job fail `exit 127` daily,
    silently, until someone reads `launchctl list`. system_inventory owns the
    truth; this is doctor's daily reader (the 55fee10 consolidation leaked 4
    such orphans for days before a SWEEP caught them — 2026-06-24)."""
    try:
        from system_inventory import collect_orphan_scripts

        orphans = collect_orphan_scripts()
    except Exception as exc:
        return [Check("launchd-integrity", "global").warn(f"check failed: {exc}")]
    if not orphans:
        return [
            Check("launchd-integrity", "global").ok(
                "all loaded agent-infra jobs resolve their scripts"
            )
        ]
    checks = []
    for o in orphans:
        exit_note = f", exit {o['last_exit']}" if o.get("last_exit") else ""
        checks.append(
            Check(f"launchd-integrity:{o['name']}", "global").fail(
                f"loaded but script deleted{exit_note}: {', '.join(o['missing_paths'])} "
                f"— `launchctl bootout gui/$(id -u)/{o['label']}` + rm the plist, or restore the script"
            )
        )
    return checks


def check_launchd_job_health() -> list[Check]:
    """Jobs that ARE loaded, intact, and spawnable — but failing or not firing.

    The lagging half the script-integrity check explicitly defers, plus the one
    failure mode no other check sees: a job that never fires at all. Both are
    silent by construction — launchctl records a `last_exit` nobody reads, and a
    job that stops firing produces no error because it produces no run.

    Measured 2026-08-18, with nothing surfacing any of it: agentlogs-archive
    exit 1 for two weeks (a venv shadow served stale code, so the weekly archive
    + prune never ran), test-health exit 1 (the job whose purpose is catching
    broken tests — 22 test-collection errors had accumulated in genomics),
    pulse-tick exit 1, and spend-alarm not fired since 2026-08-05 (~598 missed
    runs on the job that warns about compute overspend).

    Monitors owe liveness proof for the same reason gates owe positive controls:
    an alarm that has never fired and an alarm that cannot fire look identical.
    """
    checks: list[Check] = []
    try:
        from system_inventory import collect_launchd_jobs, collect_stale_jobs

        jobs = [j for j in collect_launchd_jobs() if not j.get("unavailable")]
        stale = collect_stale_jobs()
    except Exception as exc:
        return [Check("launchd-job-health", "global").warn(f"check failed: {exc}")]

    failing = [j for j in jobs if j.get("last_exit") not in (0, None)]
    for job in failing:
        checks.append(
            Check(f"launchd-exit:{job['name']}", "global").fail(
                f"last run exited {job['last_exit']} — read "
                f"~/.claude/logs/{job['name']}.err, or run its ProgramArguments by hand"
            )
        )
    for job in stale:
        days = job["age_s"] // 86400
        checks.append(
            Check(f"launchd-stale:{job['name']}", "global").fail(
                f"has not fired in {days}d (~{job['missed_runs']} missed runs, period "
                f"{job['period_s']}s, last {job['last_run'][:16]}) — job is loaded but dead"
            )
        )
    if not checks:
        checks.append(
            Check("launchd-job-health", "global").ok(
                f"{len(jobs)} jobs: all last-exited 0 and firing on schedule"
            )
        )
    return checks


def check_launchd_spawn_health() -> list[Check]:
    """A loaded launchd job that launchd cannot even spawn (EX_CONFIG, no process).

    Distinct from script-integrity (script deleted) and from a job that runs and
    fails: `job state = spawn failed` means launchd could not exec at all — e.g.
    StandardOutPath unwritable. 2026-07-11 incident: ~/.claude/logs was symlinked
    to /Volumes/2TBPNY; ALL 11 agent-infra jobs spawn-failed silently for 3 days
    (indexer, archive, spend-alarm, vendor-sweep, ...) until a storage question
    surfaced it. launchctl list shows only the stale last-exit 78 — this check
    reads the authoritative per-job state."""
    uid = os.getuid()
    try:
        listing = subprocess.run(
            ["launchctl", "list"], capture_output=True, text=True, timeout=10
        ).stdout
    except Exception as exc:
        return [Check("launchd-spawn", "global").warn(f"launchctl list failed: {exc}")]
    labels = [line.split()[-1] for line in listing.splitlines() if "com.agent-infra." in line]
    failed = []
    for label in labels:
        try:
            info = subprocess.run(
                ["launchctl", "print", f"gui/{uid}/{label}"],
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout
        except Exception:
            continue
        if "job state = spawn failed" in info:
            failed.append(label)
    if not failed:
        return [
            Check("launchd-spawn", "global").ok(f"no spawn-failed jobs among {len(labels)} loaded")
        ]
    return [
        Check(f"launchd-spawn:{label}", "global").fail(
            "job state = spawn failed — launchd cannot exec it (check StandardOut/ErrorPath "
            "is a writable LOCAL path, not a symlink onto an external volume; then "
            f"`launchctl kickstart -k gui/{uid}/{label}`)"
        )
        for label in failed
    ]


FSEVENTSD_RSS_WARN_BYTES = 4 << 30
SWAP_USED_WARN_BYTES = 16 << 30
_SWAP_USED = re.compile(r"used = ([\d.]+)([KMGT])")
_UNITS = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}


def parse_swap_used(text: str) -> int | None:
    """Bytes of swap in use from `sysctl vm.swapusage` ("... used = 10540.88M ...")."""
    m = _SWAP_USED.search(text or "")
    return int(float(m.group(1)) * _UNITS[m.group(2)]) if m else None


def parse_fseventsd_rss(text: str) -> int | None:
    """Bytes of fseventsd RSS from `ps -axo rss=,comm=` (RSS in KiB); None if absent."""
    for line in (text or "").splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit() and parts[1].rstrip().endswith("/fseventsd"):
            return int(parts[0]) * 1024
    return None


def check_memory_pressure(
    swap_used: int | None = None,
    fseventsd_rss: int | None = None,
    *,
    read: bool = True,
) -> list[Check]:
    """Warn when swap or fseventsd's RSS shows file churn is eating the Mac.

    On 2026-12-02 the 18 GB Mac reached 34 GB of swap with fseventsd at 28 GB RSS: hooks
    and test runs left ~110k files in /tmp that nothing reaped, and fseventsd tracks every
    create/unlink. Thresholds: fseventsd > 4 GB, swap > 16 GB.
    """
    if read:
        swap_used = parse_swap_used(run(["sysctl", "vm.swapusage"]) or "")
        fseventsd_rss = parse_fseventsd_rss(run(["ps", "-axo", "rss=,comm="]) or "")
    c = Check("host:memory-pressure", "global")
    gib = 1 << 30
    alarms = []
    if fseventsd_rss is not None and fseventsd_rss > FSEVENTSD_RSS_WARN_BYTES:
        alarms.append(
            f"fseventsd RSS {fseventsd_rss / gib:.1f} GB > 4 GB (file churn: reap /tmp, "
            "pytest basetemps, worktrees; restarting fseventsd needs sudo)"
        )
    if swap_used is not None and swap_used > SWAP_USED_WARN_BYTES:
        alarms.append(f"swap used {swap_used / gib:.1f} GB > 16 GB")
    if alarms:
        return [c.warn("; ".join(alarms))]
    if swap_used is None or fseventsd_rss is None:
        missing = [n for n, v in (("swap", swap_used), ("fseventsd", fseventsd_rss)) if v is None]
        return [c.warn(f"[DEGRADED] could not read {', '.join(missing)}")]
    return [c.ok(f"swap {swap_used / gib:.1f} GB, fseventsd {fseventsd_rss / gib:.2f} GB")]


def check_janitor_receipts() -> list[Check]:
    """Silent-motor death plane (observe 2026-08-11 B3 v1).

    Motors that should run nightly write ~/.cache/reclaim/<motor>.receipt.json.
    Alarm only on last_success >36h or error_class set. Missing receipt for a
    motor that has never been wired = warn (not fail) until first successful write.
    """
    checks: list[Check] = []
    try:
        from janitor_receipt import DEFAULT_MAX_AGE_HOURS, DEFAULT_MOTORS, stale_motors
    except ImportError:
        return [Check("janitor:receipts", "global").warn("janitor_receipt import failed")]

    # Motors that reclaim-rotate-cron / worktree-reap-cron / worktree_gc actually write.
    # uv_cache_prune is opportunistic (skips whenever a live `uv run` holds the cache lock)
    # so it stays optional/warn-only instead of hard-failing doctor on normal agent activity.
    wired = ("worktree_gc", "worktree_reap", "reclaim_rotate")
    rows = stale_motors(wired, max_age_hours=DEFAULT_MAX_AGE_HOURS)
    for r in rows:
        c = Check(f"janitor:{r['motor']}", "global")
        st = r["status"]
        if st == "ok":
            checks.append(c.ok(r["message"]))
        elif st == "missing":
            # First nights after deploy have no history — warn until first fire
            checks.append(c.warn(r["message"]))
        elif st in ("stale", "error"):
            checks.append(c.fail(r["message"]))
        else:
            checks.append(c.warn(r["message"]))
    # Also surface optional motors (archive) as warn-only if present+stale
    optional = [m for m in DEFAULT_MOTORS if m not in wired]
    for r in stale_motors(tuple(optional), max_age_hours=DEFAULT_MAX_AGE_HOURS):
        if r["status"] in ("stale", "error"):
            c = Check(f"janitor:{r['motor']}", "global")
            checks.append(c.warn(r["message"]))
    return checks


def check_agentlogs_archive_recency(
    stamp: Path = CLAUDE_DIR / "logs" / "agentlogs-archive.ok",
) -> list[Check]:
    """How long since the last complete on-demand `just agentlogs-archive` run.

    The recipe touches the stamp only after snapshot, prune, raw-file archive and
    vendor-store maintenance all succeed. Prune runs only inside that recipe, after
    a verified snapshot, so a late run cannot lose history; it lets the live DB
    (~0.5GB/day) and the raw-file corpus grow. Warn past 14 days. Reads the local
    stamp, so it works with 2TBPNY unplugged."""
    c = Check("agentlogs-archive-recency", "global")
    hint = "run `just agentlogs-archive` with 2TBPNY plugged in (~1h)"
    if not stamp.exists():
        return [c.warn(f"no completed archive run recorded ({stamp}) — {hint}")]
    age_days = (time.time() - stamp.stat().st_mtime) / 86400
    msg = f"last complete archive run {age_days:.1f}d ago (on demand)"
    if age_days > 14:
        return [c.warn(f"{msg} — {hint}")]
    return [c.ok(msg)]


def check_prior_context_index_age(
    index: Path = Path.home() / ".cache" / "agent-infra" / "prior-context" / "index",
) -> list[Check]:
    """Age of the turn-level embedding index (scripts/prior-context-index).
    Built 2026-07-17 and never rebuilt until 2026-12-02: nothing reported it."""
    c = Check("prior-context-index-age", "global")
    hint = "run `just prior-context-rebuild` (reads history on 2TBPNY when mounted)"
    current = index / "current.json"
    if not current.exists():
        return [c.warn(f"no prior-context index at {index} — {hint}")]
    try:
        gen = json.loads(current.read_text())["generation_id"].split(".")[0]
        built = datetime.strptime(gen, "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    except (ValueError, KeyError) as exc:
        return [c.warn(f"unreadable {current}: {exc}")]
    age = (datetime.now(timezone.utc) - built).total_seconds() / 86400
    msg = f"prior-context index built {age:.1f}d ago"
    return [c.warn(f"{msg} — {hint}")] if age > 14 else [c.ok(msg)]


def check_agentlogs_ingest_lag() -> list[Check]:
    """Is agentlogs actually INGESTING? The archive-recency check above is about
    retention safety (cadence vs the 30d prune) and says nothing about this.

    2026-07-25: the weekly archive silently failed for 11 days (external SSD not
    mounted when the job fired), so raw logs were never relocated; the corpus grew
    to 27k files and every 2h indexer run blew its --max-run-seconds budget (exit
    75) before reaching the claude vendor. Result: 16h with no successful index —
    while archive-recency still read `ok` at 11d (its warn threshold is 14d) and
    every agentlogs-backed consumer (observe, blindspot, supervision-kpi,
    prior-context, harvest) silently served stale answers.

    Corpus size is the mechanism; ingest lag is the PRINCIPAL signal — check that.
    Indexer cadence is 2h, so warn at 6h (three missed runs), fail at 12h."""
    c = Check("agentlogs-ingest-lag", "global")
    db_path = CLAUDE_DIR / "agentlogs.db"
    if not db_path.exists():
        return [c.warn("agentlogs.db absent — nothing to index yet")]
    try:
        con = open_db_ro(db_path)
        row = con.execute("SELECT MAX(start_ts) FROM sessions").fetchone()
    except Exception as exc:  # noqa: BLE001 — health check must not crash doctor
        return [c.warn(f"unreadable: {str(exc)[:80]}")]
    newest = row[0] if row else None
    if not newest:
        return [c.warn("no sessions in agentlogs.db")]
    try:
        ts = datetime.fromisoformat(str(newest).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
    except ValueError:
        return [c.warn(f"unparseable newest session ts: {newest}")]
    lag_h = (datetime.now(timezone.utc) - ts).total_seconds() / 3600
    msg = f"newest indexed session {lag_h:.1f}h old (indexer cadence 2h)"
    if lag_h > 12:
        return [
            c.fail(
                msg + " — indexer not completing; check corpus size "
                "(`just agentlogs-archive`) and com.agent-infra.agentlogs-index"
            )
        ]
    if lag_h > 6:
        return [c.warn(msg + " — three missed runs; check indexer exit codes")]
    return [c.ok(msg)]


def check_agentlogs_session_roles(db_path: Path | None = None) -> list[Check]:
    """Do new Claude, Codex and Cursor sessions still get a session_role?

    The adapters read each vendor's own origin stamp (Claude entrypoint, Codex
    session_meta source, the Cursor CLI chat store). If a vendor renames a stamp, new
    sessions land NULL (undetermined) and every operator-filtered consumer silently
    drops them. The proxy this replaced was wrong both ways for months (agent-infra
    8decc46). Window: 3 days back to 6 hours ago; older NULLs are transcripts past
    retention, and a fresh session can be NULL until its parent transcript lands."""
    c = Check("agentlogs-session-roles", "global")
    db_path = db_path or CLAUDE_DIR / "agentlogs.db"
    if not db_path.exists():
        return [c.warn("agentlogs.db absent — nothing to index yet")]
    now = datetime.now(timezone.utc)
    window = ((now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S"),
              (now - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%S"))
    from agentlogs.vendors import role_tracked_vendors

    tracked = role_tracked_vendors()
    placeholders = ", ".join("?" for _ in tracked)
    try:
        con = open_db_ro(db_path)
        rows = con.execute(
            "SELECT vendor, COUNT(*), SUM(session_role IS NULL) FROM sessions "
            f"WHERE vendor IN ({placeholders}) AND start_ts >= ? AND start_ts < ? "
            "GROUP BY vendor",
            (*tracked, *window),
        ).fetchall()
    except Exception as exc:  # noqa: BLE001 — health check must not crash doctor
        return [c.warn(f"unreadable: {str(exc)[:80]}")]
    missing = [(vendor, int(null), int(n)) for vendor, n, null in rows if null]
    if not missing:
        return [c.ok(f"{sum(int(n) for _, n, _ in rows)} sessions (3d) all have a role")]
    detail = ", ".join(f"{vendor} {null}/{n}" for vendor, null, n in missing)
    return [c.warn(f"sessions without a session_role: {detail} — did a vendor change its "
                   "origin stamp? see session_role() in src/agentlogs/adapters/")]


def check_metered_spend() -> list[Check]:
    """Surface today's genuinely-billed (transport==api) llmx spend across ALL surfaces.

    A Bash hook cannot see metered calls made inside backgrounded workers / Python
    subprocesses (the $70-silent-spend gap, improvement-log 2026-06-25).
    Every llmx call lands in the funnel ledger regardless of surface, so a daily rollup over
    `transport==api` rows makes background spend visible. Fail at the constitutional daily
    cap (invariants.md; the figure comes from llmx spend_guard via usage-check), warn at
    half of it. The hard block itself is llmx spend_guard.
    """
    c = Check("metered-spend:today", "global")
    out = run(
        [
            "uv",
            "run",
            "python3",
            str(Path(__file__).parent / "usage-check.py"),
            "--metered-today",
            "--json",
        ],
        cwd=str(Path(__file__).parent.parent),
        timeout=20,
    )
    if out is None:
        return [c.ok("usage-check unavailable — skipped")]
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return [c.ok("unparseable — skipped")]
    spend = data.get("metered_total_usd", 0.0)
    calls = data.get("metered_calls", 0)
    top = data.get("by_spender", [])
    who = f" top={top[0]['caller']}@{top[0]['repo']}" if top else ""
    cap = float(data["daily_cap_usd"])
    if spend >= cap:
        return [c.fail(f"${spend:.2f} metered today ({calls} calls, cap ${cap:.0f}){who}")]
    if data.get("cost_complete") is False:
        return [c.warn(f"known subtotal ${spend:.2f}; {data.get('unknown_cost_calls', 0)} metered calls have unknown cost{who}")]
    if spend >= cap / 2:
        return [c.warn(f"${spend:.2f} metered today ({calls} calls, cap ${cap:.0f}){who}")]
    return [c.ok(f"${spend:.2f} metered today ({calls} calls)")]
def check_secret_env_scope() -> list[Check]:
    """Paid LLM keys only as <NAME>_METERED; risky and unused keys out of the shell.

    The one definition is ~/dotfiles/scripts/secret-env-policy.sh, sourced by
    ~/dotfiles/.zshrc right after the sops store loads (2026-09-23; Gemini joined the
    metered class 2026-10-14). SDKs read the standard names on their own,
    so a leak re-opens silent API spend. Probes a fresh interactive shell and the
    ~/.env names that dotenv loaders walk up to. Reads names only, never values.
    """
    c = Check("secret-env-scope", "global")
    policy = Path.home() / "dotfiles/scripts/secret-env-policy.sh"
    if not policy.exists():
        return [c.warn(f"{policy} missing; every stored key reaches every shell")]
    base = [
        "env", "-i", f"HOME={Path.home()}", f"USER={os.environ.get('USER', '')}",
        "PATH=/usr/bin:/bin:/opt/homebrew/bin", "TERM=xterm", "zsh",
    ]
    names = run(
        base + ["-c", f'source "{policy}"; print -r -- $SECRET_METERED_KEYS; '
                      "print -r -- $SECRET_DROPPED_KEYS"],
        timeout=10,
    )
    if not names or len(names.splitlines()) != 2:
        return [c.warn("could not read the key lists from secret-env-policy.sh")]
    metered_line, dropped_line = names.splitlines()
    metered, dropped = metered_line.split(), dropped_line.split()
    watched = metered + dropped
    probe = "for v in " + " ".join(watched) + '; do [ -n "${(P)v}" ] && print $v; done; exit 0'
    out = run(base + ["-i", "-c", probe], timeout=20)
    if out is None:
        return [c.ok("zsh probe unavailable — skipped")]
    problems = []
    leaked = [word for word in out.split() if word in watched]
    if leaked:
        problems.append(f"fresh shells export {', '.join(leaked)}")
    dotenv = Path.home() / ".env"
    if dotenv.exists():
        in_file = {
            line.removeprefix("export ").split("=", 1)[0].strip()
            for line in dotenv.read_text().splitlines()
            if "=" in line and not line.lstrip().startswith("#")
        }
        standard = sorted(in_file & set(metered))
        if standard:
            problems.append(f"~/.env still names {', '.join(standard)} (dotenv walkers load it)")
    if problems:
        return [c.warn("; ".join(problems))]
    return [c.ok(f"{len(metered)} paid keys only as *_METERED; {len(dropped)} dropped names absent")]
def check_mcp_venv_launch() -> list[Check]:
    """MCP servers launched straight from a project venv need that venv complete.

    Since 2026-09-23 the stdio servers start as <repo>/.venv/bin/<entry> instead of
    `uv run --directory <repo>`, which re-synced at every session start and held the uv
    cache lock. Nothing syncs these venvs at launch now, so a dependency added to a
    lockfile without a `uv sync` would fail the server at import. `--inexact` ignores
    extra packages (test deps), which don't matter for launching.
    """
    c = Check("mcp-venv-launch", "global")
    commands: set[str] = set()
    sources = [PROJECTS_DIR.glob("*/.mcp.json"), [Path.home() / ".claude.json"]]
    for source in sources:
        for cfg in source:
            try:
                servers = json.loads(cfg.read_text()).get("mcpServers", {})
            except (OSError, json.JSONDecodeError):
                continue
            commands.update(s.get("command", "") for s in servers.values() if isinstance(s, dict))
    codex = Path.home() / ".codex/config.toml"
    if codex.exists():
        import tomllib

        try:
            servers = tomllib.loads(codex.read_text()).get("mcp_servers", {})
            commands.update(s.get("command", "") for s in servers.values() if isinstance(s, dict))
        except tomllib.TOMLDecodeError:
            pass
    roots: dict[Path, list[str]] = {}
    for command in commands:
        if "/.venv/bin/" in command:
            root = Path(command.split("/.venv/bin/")[0])
            roots.setdefault(root, []).append(command)
    if not roots:
        return [c.ok("no MCP server launches from a project venv")]
    problems = []
    for root, cmds in sorted(roots.items()):
        missing = [cmd for cmd in cmds if not os.access(cmd, os.X_OK)]
        if missing:
            problems.append(f"{root.name}: missing {', '.join(Path(m).name for m in missing)}")
            continue
        out = subprocess.run(
            ["uv", "sync", "--check", "--inexact", "--directory", str(root)],
            capture_output=True, text=True, timeout=60,
        )
        if out.returncode != 0:
            problems.append(f"{root.name}: venv behind its lockfile (run `uv sync` there)")
    if problems:
        return [c.warn("; ".join(problems))]
    return [c.ok(f"{len(roots)} MCP venvs complete for their lockfiles")]


def check_telemetry_freshness() -> list[Check]:
    """Detect silent hook failures by comparing transcript activity to receipt/log output."""
    checks = []
    now = time.time()
    cutoff = now - 86400  # 24 hours
    cutoff_dt = datetime.now(timezone.utc) - timedelta(hours=24)

    # 1. Count JSONL transcript files modified in last 24h
    projects_base = CLAUDE_DIR / "projects"
    transcript_count = 0
    if projects_base.exists():
        for jsonl in projects_base.glob("-Users-alien-Projects-*/*.jsonl"):
            try:
                if jsonl.stat().st_mtime > cutoff:
                    transcript_count += 1
            except OSError:
                continue

    # 2. Count receipt entries in last 24h
    receipts_path = CLAUDE_DIR / "session-receipts.jsonl"
    receipt_count = 0
    if receipts_path.exists():
        try:
            for line in receipts_path.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    ts = entry.get("ts", "")
                    if ts:
                        entry_dt = datetime.fromisoformat(ts).replace(tzinfo=timezone.utc)
                        if entry_dt >= cutoff_dt:
                            receipt_count += 1
                except (json.JSONDecodeError, ValueError):
                    continue
        except OSError:
            pass

    # 3. Count session-log entries in last 24h
    session_log_path = CLAUDE_DIR / "session-log.jsonl"
    session_log_count = 0
    if session_log_path.exists():
        try:
            for line in session_log_path.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    ts = entry.get("ts", "")
                    if ts:
                        entry_dt = datetime.fromisoformat(ts).replace(tzinfo=timezone.utc)
                        if entry_dt >= cutoff_dt:
                            session_log_count += 1
                except (json.JSONDecodeError, ValueError):
                    continue
        except OSError:
            pass

    # 4-7. Compare and report
    if transcript_count == 0:
        c = Check("telemetry:freshness", "global")
        checks.append(c.ok("No sessions in last 24h — skipped"))
        return checks

    # Receipt check
    c_receipt = Check("telemetry:receipts", "global")
    if receipt_count == 0:
        c_receipt.fail(
            f"SessionEnd receipt hook not firing ({transcript_count} transcripts, 0 receipts in 24h)"
        )
    elif receipt_count / transcript_count < 0.5:
        c_receipt.warn(
            f"Receipt coverage low ({receipt_count}/{transcript_count} = {receipt_count / transcript_count:.0%} in 24h)"
        )
    else:
        c_receipt.ok(f"{receipt_count} receipts / {transcript_count} transcripts in 24h")
    checks.append(c_receipt)

    # Session-log check
    c_log = Check("telemetry:session-log", "global")
    if session_log_count == 0:
        c_log.fail(
            f"SessionEnd session-log hook not firing ({transcript_count} transcripts, 0 session-log entries in 24h)"
        )
    elif session_log_count / transcript_count < 0.5:
        c_log.warn(
            f"Session-log coverage low ({session_log_count}/{transcript_count} = {session_log_count / transcript_count:.0%} in 24h)"
        )
    else:
        c_log.ok(f"{session_log_count} log entries / {transcript_count} transcripts in 24h")
    checks.append(c_log)

    # Close-queue drain check: unprocessed intents aging past 48h = the drain is
    # wedged (the 2026-06-18→07-06 starvation sat 18 days with zero signal; a
    # backlog-age check catches the class on day 2 regardless of digest cadence).
    c_drain = Check("telemetry:close-queue-drain", "global")
    queue_dir = CLAUDE_DIR / "close-queue"
    stale_cutoff = now - 48 * 3600
    unprocessed_total = 0
    stale_count = 0
    oldest_age_h = 0.0
    if queue_dir.is_dir():
        for intent_file in queue_dir.glob("*.json"):
            try:
                intent = json.loads(intent_file.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            if intent.get("processed"):
                continue
            unprocessed_total += 1
            mtime = intent_file.stat().st_mtime
            if mtime < stale_cutoff:
                stale_count += 1
                oldest_age_h = max(oldest_age_h, (now - mtime) / 3600)
    if stale_count:
        c_drain.fail(
            f"{stale_count} close-intents unprocessed >48h (oldest {oldest_age_h:.0f}h; "
            f"{unprocessed_total} pending total) — run reflect_session_close.py --drain"
        )
    else:
        c_drain.ok(f"{unprocessed_total} pending close-intents, none older than 48h")
    checks.append(c_drain)

    return checks


# --- Main ---


def check_orphaned_findings() -> list[Check]:
    """Report-only ratchet: flag trending-scout memos with adopt-grade verdicts
    not yet routed to improvement-log (the loop's read path).

    Sibling to `orphan_check.py` (pulse drift) — same generation-without-consumption
    disease, findings axis. Advisory; a flag means a memo's findings never reached
    the loop. Re-verify + promote live ones via `just orphan-findings`. See
    decisions/2026-06-04-consumption-over-autonomy.md Finding 1."""
    c = Check("global:orphan-findings", "global")
    try:
        import orphan_findings

        rep = orphan_findings.scan(all_memos=True)
    except Exception as e:  # noqa: BLE001 — advisory, fail open
        return [c.warn(f"orphan_findings unavailable: {str(e)[:80]}")]
    flagged = rep["flagged_memos"]
    if not flagged:
        return [c.ok(f"{rep['actionable']} actionable verdicts, 0 un-harvested")]
    memos = ", ".join(
        m["memo"].replace("trending-scout-", "ts-").replace(".md", "") for m in flagged[:5]
    )
    extra = f" (+{len(flagged) - 5})" if len(flagged) > 5 else ""
    return [
        c.warn(
            f"{rep['orphaned_findings']} un-harvested finding(s) in "
            f"{len(flagged)} memo(s): {memos}{extra} — "
            f"promote live ones via `just orphan-findings`"
        )
    ]


def check_decisions_pending() -> list[Check]:
    """Surface the escalation queue so it isn't write-only.

    decisions-pending/ holds sign-off-ready items the loop escalated (taste/money/
    irreversible/shared/discovery). Nothing else notifies the human, so an unread
    item ages silently — defeating the 'wake up to N ideas, say yes/no' point.
    Advisory: report the count + flag any item older than 7 days."""
    c = Check("global:decisions-pending", "global")
    d = PROJECTS_DIR / "agent-infra" / "decisions-pending"
    if not d.is_dir():
        return [c.ok("no escalation queue")]
    items = [p for p in d.glob("*.md") if p.name != "README.md"]
    if not items:
        return [c.ok("0 pending decisions")]
    import time

    stale = [p for p in items if (time.time() - p.stat().st_mtime) > 7 * 86400]
    names = ", ".join(p.stem for p in items[:5])
    if stale:
        return [
            c.warn(
                f"{len(items)} pending decision(s) — {len(stale)} >7d unread: {names} — review/disposition"
            )
        ]
    return [c.warn(f"{len(items)} pending decision(s) awaiting sign-off: {names}")]


def check_agentlogs_indexer() -> list[Check]:
    """Surface a stalled cross-vendor session indexer.

    The agentlogs indexer (launchd, every 2h) is the substrate for the agentlogs
    CLI, /observe lever's measure step, and the tool-friction back-edge. It can stall
    silently: a single hung `executemany` holds the fcntl lock, every later cron
    fire hits IndexerLockBusy and exits 0, and the vendor's `indexer_runs` row
    sits 'running' forever — which is exactly how Codex went dark for a month
    (PID 1897, 18h CPU). `v_indexer_health` recorded it the whole time but had
    zero readers. This is that reader: warn if a vendor hasn't had a successful
    index in 48h, or if a run has been 'running' for >2h (a dead/hung holder).
    """
    import sqlite3

    checks: list[Check] = []
    db_path = CLAUDE_DIR / "agentlogs.db"
    if not db_path.exists():
        return [Check("indexer", "global").warn("agentlogs.db not found")]
    try:
        # mode=ro (not immutable=1) — the DB is live/WAL; immutable would risk
        # stale reads while the indexer writes. ro respects WAL + locks.
        con = open_db_ro(db_path)
    except sqlite3.Error as exc:
        return [Check("indexer", "global").warn(f"cannot open agentlogs.db: {exc}")]
    try:
        rows = con.execute(
            "SELECT vendor, last_success_at, success_7d FROM v_indexer_health"
        ).fetchall()
        stuck = con.execute(
            "SELECT vendor, count(*) FROM indexer_runs "
            "WHERE status='running' AND started_at < datetime('now','-2 hours') "
            "GROUP BY vendor"
        ).fetchall()
    except sqlite3.Error as exc:
        return [Check("indexer", "global").warn(f"query failed: {exc}")]
    finally:
        con.close()

    now = datetime.now(timezone.utc)
    for vendor, last_success_at, success_7d in rows:
        c = Check(f"indexer:{vendor}", "global")
        if not last_success_at:
            checks.append(c.warn("no successful index on record"))
            continue
        try:
            last = datetime.fromisoformat(last_success_at.replace("Z", "+00:00"))
            age_h = (now - last).total_seconds() / 3600
        except (ValueError, AttributeError):
            checks.append(c.warn(f"unparseable last_success_at={last_success_at!r}"))
            continue
        if age_h > 48:
            checks.append(
                c.warn(f"stale: last success {age_h:.0f}h ago (>48h), {success_7d} ok/7d")
            )
        else:
            checks.append(c.ok(f"fresh ({age_h:.0f}h ago)"))

    for vendor, n in stuck:
        checks.append(
            Check(f"indexer:{vendor}", "global").warn(
                f"{n} run(s) stuck 'running' >2h — likely a hung/dead holder; reap + investigate"
            )
        )

    try:
        row = con.execute("SELECT MAX(authored_at) FROM git_commits").fetchone()
        if row and row[0]:
            try:
                last_git = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
                age_d = (now - last_git).total_seconds() / 86400
                c = Check("agentlogs:git-import-cache", "global")
                if age_d > 3:
                    checks.append(
                        c.warn(
                            f"git_commits cache stale: newest {age_d:.0f}d ago (>3d) — "
                            f"run `agentlogs git-import` or rely on whence reconstruct"
                        )
                    )
                else:
                    checks.append(c.ok(f"git_commits fresh ({age_d:.1f}d ago)"))
            except (ValueError, TypeError):
                pass
    except sqlite3.Error:
        pass
    return checks


def check_uv_tool_editables() -> list[Check]:
    """Validate uv-tool editable installs still point at real source dirs.

    A `uv tool install --editable` records the source dir in uv-receipt.toml
    (`editable = "..."`) and in a `_editable_impl_*.pth`. When a package is
    promoted/moved — e.g. a package moved from a monorepo to a standalone repo —
    the pointer goes stale: the
    import can half-work off a leftover copy while the CLI entry point is gone,
    and NO launchd/import check catches it (the library still imports; only
    invoking the CLI fails). 2026-06-14: the `corpus` CLI was dead for exactly
    this reason and a full /observe health loop missed it — every check was
    green because none exercised this surface. Deterministic: the recorded
    source dir either exists or it doesn't.
    """
    import re

    checks: list[Check] = []
    tools_dir = Path.home() / ".local" / "share" / "uv" / "tools"
    if not tools_dir.is_dir():
        return checks  # no uv tools on this machine

    seen: set[tuple[str, str]] = set()  # (tool, source_dir)
    for tool_dir in sorted(tools_dir.iterdir()):
        if not tool_dir.is_dir():
            continue
        tool = tool_dir.name
        receipt = tool_dir / "uv-receipt.toml"
        if receipt.exists():
            for m in re.finditer(r'editable\s*=\s*"([^"]+)"', receipt.read_text()):
                seen.add((tool, m.group(1)))
        for pth in tool_dir.glob("lib/python*/site-packages/_editable_impl_*.pth"):
            content = pth.read_text().strip()
            target = content.splitlines()[0].strip() if content else ""
            if target.startswith("/"):
                seen.add((tool, target))

    if not seen:
        return checks
    dead = [(t, s) for t, s in sorted(seen) if not Path(s).is_dir()]
    for tool, src in dead:
        checks.append(
            Check(f"uv-tool:{tool}", "global").warn(
                f"editable -> MISSING {src} (stale pointer; package moved? "
                f"fix: uv tool install --force --editable <new-path>)"
            )
        )
    checks.append(
        Check("uv-tools", "global").ok(
            f"{len(seen) - len(dead)}/{len(seen)} editable installs resolve"
        )
    )
    return checks


def _normalize_dist(name: str) -> str:
    import re

    return re.sub(r"[-_.]+", "-", name).lower()


def missing_declared_deps(pyproject: Path, installed: set[str]) -> list[str]:
    """Names in pyproject [project].dependencies that are not among ``installed`` dists."""
    import re
    import tomllib

    try:
        deps = tomllib.loads(pyproject.read_text()).get("project", {}).get("dependencies", [])
    except (OSError, tomllib.TOMLDecodeError):
        return []
    have = {_normalize_dist(n) for n in installed}
    names = [re.split(r"[\s<>=!~;\[(@]", d.strip(), maxsplit=1)[0] for d in deps]
    return sorted(n for n in names if n and _normalize_dist(n) not in have)


def check_uv_tool_dep_drift() -> list[Check]:
    """Editable uv tools must have every dependency their source pyproject declares.

    `uv tool install --editable` resolves dependencies once. A dependency added to
    the source later never reaches the tool env, so the CLI fails only on the code
    path that imports it. 2026-10-14: research-mcp's `corpus` tool env lacked
    `modal`, the default PDF parser's dependency, for three weeks.
    """
    import re

    c = Check("uv-tool-deps", "global")
    tools_dir = Path.home() / ".local" / "share" / "uv" / "tools"
    if not tools_dir.is_dir():
        return []
    problems, checked = [], 0
    for tool_dir in sorted(p for p in tools_dir.iterdir() if p.is_dir()):
        receipt = tool_dir / "uv-receipt.toml"
        python = tool_dir / "bin" / "python"
        if not receipt.exists() or not python.exists():
            continue
        for src in re.findall(r'editable\s*=\s*"([^"]+)"', receipt.read_text()):
            pyproject = Path(src) / "pyproject.toml"
            if not pyproject.exists():
                continue  # check_uv_tool_editables reports dead pointers
            out = subprocess.run(
                [str(python), "-c",
                 "import importlib.metadata as m; print('\\n'.join(d.metadata['Name'] or '' for d in m.distributions()))"],
                capture_output=True, text=True, timeout=30,
            )
            if out.returncode != 0:
                problems.append(f"{tool_dir.name}: could not list installed packages")
                continue
            checked += 1
            missing = missing_declared_deps(pyproject, set(out.stdout.split()))
            if missing:
                problems.append(
                    f"{tool_dir.name} lacks {', '.join(missing)} "
                    f"(uv tool install --force --editable {src})"
                )
    if problems:
        return [c.warn("; ".join(problems))]
    return [c.ok(f"{checked} editable tool envs have their declared dependencies")]


def check_approval_tiers() -> list[Check]:
    """Validate config/approval-tiers.json ↔ hook files ↔ global PreToolUse wiring."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import approval_tiers as at  # noqa: E402

    c = Check("approval-tiers", "global")
    chk = at.validate_manifest()
    if chk.missing_files:
        return [
            c.fail(
                f"missing hook files: {', '.join(chk.missing_files[:5])}"
                + ("…" if len(chk.missing_files) > 5 else "")
            )
        ]
    if chk.uncovered_global:
        return [
            c.warn(
                f"{len(chk.uncovered_global)} global pretool(s) not in manifest: "
                f"{', '.join(chk.uncovered_global[:4])}"
                + ("…" if len(chk.uncovered_global) > 4 else "")
            )
        ]
    n = len(at.manifest_hooks())
    g = len(at.global_pretool_hooks())
    return [c.ok(f"{n} manifest hooks, {g} global pretools covered")]


def check_critique_routing_verdict() -> list[Check]:
    """Fail-closed gate: ROUTING_VERDICT JSON must parse; pending freezes cross2 default."""
    c = Check("evals:critique-routing-verdict", "global")
    path = PROJECTS_DIR / "evals" / "critique_replay" / "ROUTING_VERDICT.md"
    if not path.is_file():
        return [c.warn("ROUTING_VERDICT.md missing — model-review default stays standard")]
    text = path.read_text()
    m = re.search(r"```json\s*(\{.*?\})\s*```", text, re.S)
    if not m:
        return [c.fail("ROUTING_VERDICT.md missing ```json block")]
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError as exc:
        return [c.fail(f"ROUTING_VERDICT JSON invalid: {exc}")]
    if data.get("status") == "pending":
        return [c.ok("ROUTING_VERDICT pending — defaults frozen at standard")]
    preset = data.get("default_preset")
    if not preset:
        return [c.fail("ROUTING_VERDICT missing default_preset")]
    return [c.ok(f"default_preset={preset}")]


def check_cross_harness_shell_env() -> list[Check]:
    """Cross-harness shell env parity — zsh footguns + Cursor hook gap detector.

    Catches the class fixed 2026-06-28: agent shells load full .zshrc (nomatch,
    alias t/dl collisions) while Cursor lacked PreToolUse guards. A dead `corpus`
    CLI hid for days because doctor never exercised home-dir shell config."""
    home = Path.home()
    zshenv = home / ".zshenv"
    zshrc = home / ".zshrc"
    agent_safe = PROJECTS_DIR / "skills" / "hooks" / "agent-zsh-safe.sh"
    claude_uv = PROJECTS_DIR / "skills" / "hooks" / "pretool-uv-python-guard.py"

    checks: list[Check] = []

    c = Check("global:shell-env-agent-zsh-safe", "global")
    if not agent_safe.is_file():
        checks.append(c.fail(f"missing {agent_safe}"))
    elif not zshenv.is_file() or "agent-zsh-safe.sh" not in zshenv.read_text():
        checks.append(c.fail("~/.zshenv does not source agent-zsh-safe.sh"))
    elif not zshrc.is_file() or "AGENT_ZSH_SAFE_PHASE=rc" not in zshrc.read_text():
        checks.append(c.fail("~/.zshrc missing rc-phase agent-zsh-safe sourcing"))
    else:
        checks.append(c.ok("agent-zsh-safe wired in zshenv + zshrc"))

    c = Check("global:shell-env-claude-uv-guard", "global")
    # Standalone hook OR absorbed into pretool-bash-dispatch (fleet dispatcher,
    # 2026-07-13) — settings may only name the dispatcher while the gate still
    # runs as GATES entry "uv-python-guard".
    if not claude_uv.is_file():
        checks.append(c.warn("pretool-uv-python-guard.py missing"))
    elif GLOBAL_SETTINGS.is_file():
        settings_txt = GLOBAL_SETTINGS.read_text()
        named = "pretool-uv-python-guard.py" in settings_txt
        via_dispatch = "pretool-bash-dispatch.py" in settings_txt
        if named or via_dispatch:
            how = "standalone" if named else "via bash-dispatch"
            checks.append(c.ok(f"Claude uv-python guard present ({how})"))
        else:
            checks.append(c.warn("Claude global settings missing uv-python guard"))
    else:
        checks.append(c.warn("Claude global settings missing"))

    return checks


def _parse_simple_gitconfig(path: Path) -> list[tuple[str, str, str]]:
    """Parse `(section, key, value)` entries from a small gitconfig file."""
    entries: list[tuple[str, str, str]] = []
    section = ""
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        m_sec = re.match(r'^\[([A-Za-z0-9_.-]+)(?:\s+"([^"]*)")?\]$', line)
        if m_sec:
            sec = m_sec.group(1).lower()
            sub = m_sec.group(2)
            section = f"{sec}.{sub}" if sub is not None else sec
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            # Strip inline comments only outside quotes (simple gitconfig values here).
            v_clean = v.strip()
            if not (v_clean.startswith('"') and v_clean.endswith('"')):
                v_clean = re.split(r"\s+[#;]", v_clean, maxsplit=1)[0].strip()
            entries.append((section, k.strip().lower(), v_clean))
    return entries


def check_agent_gitconfig(home: Path | None = None) -> list[Check]:
    """Verify agent-env.gitconfig exists and human/agent gitconfigs have not drifted.

    Claude settings.json and Codex config.toml set GIT_CONFIG_GLOBAL unconditionally to
    ~/.claude/agent-env.gitconfig. If missing, git falls back to empty global config
    (commits fail). Meanwhile `git config --global` in human or agent shells appends
    only to whichever file is active, silently splitting config unless caught.
    """
    h = home or Path.home()
    agent_cfg = h / ".claude" / "agent-env.gitconfig"
    common_cfg = h / ".gitconfig.common"
    human_cfg = h / ".gitconfig"
    codex_cfg = h / ".codex" / "config.toml"
    checks: list[Check] = []

    c_exist = Check("global:agent-gitconfig-files", "global")
    missing: list[str] = []
    for label, p in (
        ("~/.claude/agent-env.gitconfig", agent_cfg),
        ("~/.gitconfig.common", common_cfg),
        ("~/.gitconfig", human_cfg),
    ):
        try:
            if not p.is_file() or p.stat().st_size == 0:
                missing.append(label)
        except OSError:
            missing.append(label)
    if missing:
        checks.append(c_exist.fail(f"missing/empty: {', '.join(missing)} (GIT_CONFIG_GLOBAL will break git commits)"))
        return checks
    checks.append(c_exist.ok("agent-env.gitconfig, .gitconfig.common, and .gitconfig present"))

    c_drift = Check("global:agent-gitconfig-drift", "global")
    drift: list[str] = []
    human_entries = _parse_simple_gitconfig(human_cfg)
    has_human_include = False
    for sec, key, val in human_entries:
        full = f"{sec}.{key}"
        if full == "include.path" and val.endswith(".gitconfig.common"):
            has_human_include = True
        elif full == "diff.external" and val == "difft":
            continue
        else:
            drift.append(f"~/.gitconfig:{full}={val}")
    if not has_human_include:
        drift.append("~/.gitconfig missing [include] path = ~/.gitconfig.common")

    agent_entries = _parse_simple_gitconfig(agent_cfg)
    has_agent_include = False
    for sec, key, val in agent_entries:
        full = f"{sec}.{key}"
        if full == "include.path" and val.endswith(".gitconfig.common"):
            has_agent_include = True
        elif full == "core.pager" and val == "cat":
            continue
        else:
            drift.append(f"agent-env.gitconfig:{full}={val}")
    if not has_agent_include:
        drift.append("agent-env.gitconfig missing [include] path = ~/.gitconfig.common")

    if drift:
        checks.append(
            c_drift.warn(
                f"drift detected ({'; '.join(drift[:4])}"
                + ("…" if len(drift) > 4 else "")
                + ") — move shared keys into ~/.gitconfig.common"
            )
        )
    else:
        checks.append(c_drift.ok("~/.gitconfig (include+difft) and agent-env.gitconfig (include+cat) clean"))

    if codex_cfg.is_file():
        c_cx = Check("global:codex-shell-env-gitconfig", "global")
        txt = codex_cfg.read_text(encoding="utf-8", errors="replace")
        if "GIT_CONFIG_GLOBAL" in txt and "agent-env.gitconfig" in txt:
            checks.append(c_cx.ok("Codex shell_environment_policy.set pins GIT_CONFIG_GLOBAL"))
        else:
            checks.append(c_cx.warn("~/.codex/config.toml missing GIT_CONFIG_GLOBAL in [shell_environment_policy.set]"))

    return checks


def check_autocompact_settings() -> list[Check]:
    """Catch silent vendor overwrites of ~/.claude/settings.json autoCompactWindow.

    On 2026-12-04 Claude Code 2.1.337 wrote modelSettings.<model>.autoCompactWindow="auto",
    overriding top-level autoCompactWindow=400000 and pushing 10 sessions to 467K-657K.
    """
    c = Check("global:autocompact-window", "global")
    if not GLOBAL_SETTINGS.is_file():
        return [c.ok("no global settings")]
    try:
        data = json.loads(GLOBAL_SETTINGS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [c.fail(f"invalid settings.json: {exc}")]
    top_win = data.get("autoCompactWindow")
    model_settings = data.get("modelSettings") or {}
    bad: list[str] = []
    if isinstance(top_win, (int, float)) and top_win > 400_000:
        bad.append(f"top-level autoCompactWindow={top_win} > 400000")
    if isinstance(model_settings, dict):
        for model, cfg in model_settings.items():
            if not isinstance(cfg, dict):
                continue
            mw = cfg.get("autoCompactWindow")
            if mw is None:
                continue
            if mw == "auto" or (isinstance(mw, (int, float)) and mw > 400_000) or (top_win is not None and mw != top_win):
                bad.append(f"modelSettings.{model}.autoCompactWindow={mw!r} overrides top-level {top_win!r}")
    if bad:
        return [c.fail("; ".join(bad))]
    return [c.ok(f"autoCompactWindow={top_win!r}, no modelSettings override")]


def run_all_checks(project_filter: str | None = None) -> list[Check]:
    """Run all checks, optionally filtered to one project."""
    all_checks: list[Check] = []

    # Global checks
    if not project_filter:
        all_checks.extend(check_settings_json(GLOBAL_SETTINGS, "global"))
        all_checks.extend(check_memory_health())
        all_checks.extend(check_codex_tier())
        all_checks.extend(check_headless_pins())
        all_checks.extend(check_hook_matchers())
        all_checks.extend(check_stale_agents())
        all_checks.extend(check_telemetry_freshness())
        all_checks.extend(check_agentlogs_ingest_lag())
        all_checks.extend(check_prior_context_index_age())
        all_checks.extend(check_agentlogs_session_roles())
        all_checks.extend(check_metered_spend())
        all_checks.extend(check_secret_env_scope())
        all_checks.extend(check_mcp_venv_launch())
        all_checks.extend(check_test_health())
        all_checks.extend(check_orphaned_findings())
        all_checks.extend(check_decisions_pending())
        all_checks.extend(check_agentlogs_indexer())
        all_checks.extend(check_launchd_script_integrity())
        all_checks.extend(check_launchd_spawn_health())
        all_checks.extend(check_launchd_job_health())
        all_checks.extend(check_agentlogs_archive_recency())
        all_checks.extend(check_janitor_receipts())
        all_checks.extend(check_memory_pressure())
        all_checks.extend(check_uv_tool_editables())
        all_checks.extend(check_uv_tool_dep_drift())
        all_checks.extend(check_approval_tiers())
        all_checks.extend(check_critique_routing_verdict())
        all_checks.extend(check_cross_harness_shell_env())
        all_checks.extend(check_agent_gitconfig())
        all_checks.extend(check_autocompact_settings())
        all_checks.extend(check_context_load_size(CLAUDE_DIR / "rules", "global",
                                                  Path.home() / "Projects" / "skills"))

        # Global CLAUDE.md
        gc = Check("global:CLAUDE.md", "global")
        if GLOBAL_CLAUDE_MD.exists():
            lines = GLOBAL_CLAUDE_MD.read_text().count("\n")
            all_checks.append(gc.ok(f"{lines} lines"))
        else:
            all_checks.append(gc.fail("Missing"))

    # Per-project checks
    for proj in PROJECTS:
        if project_filter and proj != project_filter:
            continue
        proj_dir = PROJECTS_DIR / proj
        if not proj_dir.exists():
            c = Check("project", proj)
            all_checks.append(c.warn(f"Directory not found: {proj_dir}"))
            continue

        settings = proj_dir / ".claude" / "settings.json"
        all_checks.extend(check_settings_json(settings, proj))
        all_checks.extend(check_skill_symlinks(proj_dir))
        all_checks.extend(check_skill_frontmatter(proj_dir))
        all_checks.extend(check_context_load_size(proj_dir / ".claude" / "rules", proj,
                                                  proj_dir / ".claude" / "skills"))
        all_checks.extend(check_git_state(proj_dir))
        all_checks.extend(check_mcp(proj_dir))
        all_checks.extend(check_gitignore(proj_dir))
        all_checks.extend(check_codebase_map_gitignore(proj_dir))

    return all_checks


from common.console import con as _con


def print_results(checks: list[Check], as_json: bool = False):
    """Print check results."""
    if as_json:
        out = [
            {"name": c.name, "scope": c.scope, "status": c.status, "message": c.message}
            for c in checks
        ]
        print(json.dumps(out, indent=2))
        return

    # Group by scope
    by_scope: dict[str, list[Check]] = {}
    for c in checks:
        by_scope.setdefault(c.scope, []).append(c)

    total = len(checks)
    passes = sum(1 for c in checks if c.status == "pass")
    warns = sum(1 for c in checks if c.status == "warn")
    fails = sum(1 for c in checks if c.status == "fail")

    for scope in sorted(by_scope.keys()):
        scope_checks = by_scope[scope]
        _con.header(scope)
        for c in scope_checks:
            label = f"{c.name}  {c.message}" if c.message else c.name
            getattr(_con, c.status, _con.ok)(label)

    _con.summary(total, ok=passes, warn=warns, fail=fails)


def main():
    project_filter = None
    as_json = False

    args = sys.argv[1:]
    while args:
        arg = args.pop(0)
        if arg == "--project" and args:
            project_filter = args.pop(0)
        elif arg == "--json":
            as_json = True
        elif arg in ("--help", "-h"):
            print((__doc__ or "").strip())
            sys.exit(0)

    checks = run_all_checks(project_filter)
    print_results(checks, as_json)

    # Exit code: 1 if any failures
    if any(c.status == "fail" for c in checks):
        sys.exit(1)


if __name__ == "__main__":
    main()
