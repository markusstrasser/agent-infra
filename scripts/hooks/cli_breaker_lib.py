"""cli_breaker_lib.py — shared stdlib CLI classifier and slug resolver for hook circuit breakers.

Single source of truth imported by `pretool-circuit-breaker.py` and
`transcript-telemetry-alarm.py` so CLI detection, `--help` unlocking,
benign git predicate checks, and worktree-aware project slugging never drift.
"""
# Gov-ID: lib:cli-breaker
# goal: single definition for tracked CLI matching, --help unlock, and project-slug resolution
# verifier: scripts/hooks/test_pretool_circuit_breaker.py
# blast_radius: shared
from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path
from typing import Any

TRACKED_CLIS: tuple[str, ...] = ("cloud.py", "land.py", "modal", "cargo", "git")

CLI_HELP_HINTS: dict[str, str] = {
    "cloud.py": "uv run python3 tools/cloud/cloud.py --help",
    "land.py": "uv run python3 tools/land.py --help",
    "modal": "modal --help",
    "cargo": "cargo --help",
    "git": "git --help",
}

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SEG_SPLIT_RE = re.compile(r"(?:&&|\|\||[;|\n])")
_USAGE_ERR_RE = re.compile(
    r"unrecognized arguments|unexpected argument|unknown (?:option|flag|subcommand|command)|"
    r"no such (?:command|subcommand|option)|invalid choice|for more information, try '--help'|"
    r"error: the following required arguments|^\s*usage:\s",
    re.IGNORECASE | re.MULTILINE,
)

# Wrappers that precede the real executable in command position.
_SIMPLE_WRAPPERS = frozenset({"!", "command", "exec", "export", "nohup", "caffeinate", "hcloud-env"})
_ARG_WRAPPERS: dict[str, int] = {"timeout": 1, "nice": 0}
_UV_VALUE_FLAGS = frozenset(
    {"--project", "--directory", "--python", "-p", "--with", "--with-editable", "--env-file", "-C"}
)
_PY_VALUE_FLAGS = frozenset({"-W", "-X"})
_GIT_VALUE_FLAGS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})


def unquote_json_str(val: Any) -> str:
    """Decode agy transcript JSON-quoted arg values (`"\\"git status\\""` -> `"git status"`)."""
    s = str(val or "")
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
            if isinstance(decoded, str):
                return decoded
        except ValueError:
            pass
    return s


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48] or "default"


def resolve_project_slug(cwd: str) -> str:
    """Resolve main repo root slug across git worktrees without spawning git."""
    if not cwd:
        return "default"
    try:
        cur = Path(cwd).resolve()
    except OSError:
        return "default"
    if not cur.exists():
        return slug(cur.name) if cur.name else "default"
    if cur.is_file():
        cur = cur.parent

    for cand in (cur, *cur.parents):
        dot_git = cand / ".git"
        if dot_git.is_dir():
            return slug(cand.name)
        if dot_git.is_file():
            try:
                first = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
                if first.lower().startswith("gitdir:"):
                    raw_gd = first.split(":", 1)[1].strip()
                    gd = Path(raw_gd)
                    if not gd.is_absolute():
                        gd = (cand / gd).resolve()
                    else:
                        gd = gd.resolve()
                    # Linked worktree: <main>/.git/worktrees/<name> -> <main>
                    for p in (gd, *gd.parents):
                        if p.name == ".git" and p.parent.name:
                            return slug(p.parent.name)
            except (OSError, IndexError):
                pass
            return slug(cand.name)
    return slug(cur.name)


def _split_segments(cmd: str) -> list[list[str]]:
    """Split a shell command into token lists per pipeline/chain segment."""
    if not cmd or not cmd.strip():
        return []
    try:
        lexer = shlex.shlex(cmd, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        raw_tokens = list(lexer)
    except ValueError:
        # Unbalanced quotes: fall back to coarse split so we still fail open cleanly.
        return [part.split() for part in _SEG_SPLIT_RE.split(cmd) if part.strip()]

    segs: list[list[str]] = []
    cur: list[str] = []
    for tok in raw_tokens:
        if tok in ("&&", "||", ";", "|", "&", "\n"):
            if cur:
                segs.append(cur)
                cur = []
            continue
        cur.append(tok)
    if cur:
        segs.append(cur)
    return segs


def _parse_segment_cli(tokens: list[str]) -> tuple[str, list[str]] | None:
    """Return `(tracked_cli, remaining_args)` if segment executes a tracked CLI, else None."""
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if _ENV_ASSIGN_RE.match(tok):
            i += 1
            continue
        base = os.path.basename(tok)
        if base in _SIMPLE_WRAPPERS:
            i += 1
            continue
        if base == "env":
            i += 1
            while i < n and (tokens[i].startswith("-") or _ENV_ASSIGN_RE.match(tokens[i])):
                if tokens[i] in ("-u", "-C", "-S") and i + 1 < n:
                    i += 2
                else:
                    i += 1
            continue
        if base == "time":
            i += 1
            if i < n and tokens[i] == "-p":
                i += 1
            continue
        if base in _ARG_WRAPPERS:
            i += 1
            while i < n and tokens[i].startswith("-"):
                i += 1
            i += _ARG_WRAPPERS[base]
            continue
        break

    if i >= n:
        return None

    tok = tokens[i]
    base = os.path.basename(tok)

    # Unwrap `uv run [flags] <cmd> ...`
    if base == "uv" and i + 1 < n and tokens[i + 1] == "run":
        i += 2
        while i < n and tokens[i].startswith("-"):
            flag = tokens[i]
            if flag == "--":
                i += 1
                break
            if "=" in flag:
                i += 1
            elif flag in _UV_VALUE_FLAGS and i + 1 < n:
                i += 2
            else:
                i += 1
        if i >= n:
            return None
        tok = tokens[i]
        base = os.path.basename(tok)

    if base == "git":
        return "git", tokens[i + 1 :]
    if base in ("cargo", "lane-cargo", "remote-cargo"):
        return "cargo", tokens[i + 1 :]
    if base == "modal":
        return "modal", tokens[i + 1 :]
    if base in ("cloud.py", "land.py"):
        return base, tokens[i + 1 :]

    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", base):
        j = i + 1
        while j < n and tokens[j].startswith("-"):
            opt = tokens[j]
            if opt == "-c":
                return None  # inline code, not a script invocation
            if opt == "-m":
                if j + 1 < n and tokens[j + 1] == "modal":
                    return "modal", tokens[j + 2 :]
                return None
            if opt in _PY_VALUE_FLAGS and j + 1 < n:
                j += 2
            else:
                j += 1
        if j < n:
            script_base = os.path.basename(tokens[j])
            if script_base in ("cloud.py", "land.py"):
                return script_base, tokens[j + 1 :]
        return None

    return None


def extract_tracked_clis(cmd: str) -> list[str]:
    """Return unique tracked CLIs executed in command position in `cmd` (preserving order)."""
    seen: list[str] = []
    for seg in _split_segments(cmd):
        parsed = _parse_segment_cli(seg)
        if parsed is not None and parsed[0] not in seen:
            seen.append(parsed[0])
    return seen


def extract_tracked_cli(cmd: str) -> str | None:
    """Return the tracked CLI executed in `cmd` when unambiguous (single unique CLI), else None."""
    clis = extract_tracked_clis(cmd)
    return clis[0] if len(clis) == 1 else None


def is_clear_stop_only_cmd(cmd: str) -> bool:
    """True iff `cmd` is a single-segment `session-state-refresh.py --clear-stop <target>` call."""
    segs = _split_segments(cmd)
    if len(segs) != 1:
        return False
    tokens = segs[0]
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if _ENV_ASSIGN_RE.match(tok) or os.path.basename(tok) in _SIMPLE_WRAPPERS:
            i += 1
            continue
        break
    if i >= n:
        return False
    base = os.path.basename(tokens[i])
    if base == "uv" and i + 1 < n and tokens[i + 1] == "run":
        i += 2
        while i < n and tokens[i].startswith("-"):
            flag = tokens[i]
            if flag == "--":
                i += 1
                break
            i += 2 if (flag in _UV_VALUE_FLAGS and "=" not in flag and i + 1 < n) else 1
        if i >= n:
            return False
        base = os.path.basename(tokens[i])
    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", base):
        i += 1
        while i < n and tokens[i].startswith("-"):
            opt = tokens[i]
            if opt in ("-c", "-m"):
                return False
            i += 2 if (opt in _PY_VALUE_FLAGS and i + 1 < n) else 1
        if i >= n:
            return False
    if os.path.basename(tokens[i]) != "session-state-refresh.py":
        return False
    rest = tokens[i + 1 :]
    if "--post" in rest or "--stop" in rest:
        return False
    for idx, arg in enumerate(rest):
        if arg == "--clear-stop" and idx + 1 < len(rest) and not rest[idx + 1].startswith("-"):
            return True
        if arg.startswith("--clear-stop=") and len(arg) > len("--clear-stop="):
            return True
    return False


def _args_request_help(cli: str, args: list[str]) -> bool:
    """True when `args` invoke `--help` / `-h` / `help` before `--` (and not as a flag value)."""
    first_positional_seen = False
    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            break
        if tok in ("--help", "-h"):
            return True
        if cli == "git" and tok in _GIT_VALUE_FLAGS:
            i += 2
            continue
        if tok in ("-m", "-F", "--message"):
            i += 2
            continue
        if not tok.startswith("-"):
            if not first_positional_seen and tok == "help":
                return True
            first_positional_seen = True
        i += 1
    return False


def is_cli_help_cmd(cmd: str, cli: str | None = None) -> bool:
    """Return True if any segment invokes `cli` (or any tracked CLI when cli is None) with help."""
    for seg in _split_segments(cmd):
        parsed = _parse_segment_cli(seg)
        if parsed is None:
            continue
        seg_cli, args = parsed
        if cli is not None and seg_cli != cli:
            continue
        if _args_request_help(seg_cli, args):
            return True
    return False


def is_benign_git_predicate(cmd: str, exit_code: int) -> bool:
    """True when `cmd` is a git predicate query whose exit code 1 means false/no-match, not failure."""
    if exit_code != 1:
        return False
    for seg in _split_segments(cmd):
        parsed = _parse_segment_cli(seg)
        if parsed is None or parsed[0] != "git":
            continue
        args = parsed[1]
        i = 0
        while i < len(args) and args[i].startswith("-"):
            if args[i] in _GIT_VALUE_FLAGS:
                i += 2
            else:
                i += 1
        if i >= len(args):
            continue
        sub = args[i]
        rest = args[i + 1 :]
        if sub in ("grep", "check-ignore"):
            return True
        if sub == "diff" and ("--quiet" in rest or "--exit-code" in rest):
            return True
        if sub == "merge-base" and "--is-ancestor" in rest:
            return True
    return False


def is_cli_usage_error(output: str) -> bool:
    """True when command output looks like a CLI flag/argument usage error."""
    if not output:
        return False
    return bool(_USAGE_ERR_RE.search(output[:2000]))
