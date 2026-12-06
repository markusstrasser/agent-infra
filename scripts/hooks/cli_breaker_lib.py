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
_SIMPLE_WRAPPERS = frozenset({"!", "command", "exec", "export", "nohup", "hcloud-env"})
_CONTROL_KEYWORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "{"})
_CAFFEINATE_VALUE_FLAGS = frozenset({"-t", "-w"})
_TIMEOUT_VALUE_FLAGS = frozenset({"-s", "--signal", "-k", "--kill-after"})
_XCRUN_VALUE_FLAGS = frozenset({"--sdk", "-sdk", "--toolchain", "-toolchain"})
_CARGO_GLOBAL_VALUE_FLAGS = frozenset({"--color", "--config", "-C", "--manifest-path", "-Z", "--target-dir"})
_ARENA_BARE_CARGO_SUBCMDS = frozenset({"nextest", "test", "clippy", "build"})
_LLDB_BINS = frozenset({"lldb", "lldb-dap", "lldb-server"})
_UV_VALUE_FLAGS = frozenset(
    {
        "--project",
        "--directory",
        "--python",
        "-p",
        "--python-platform",
        "-w",
        "--with",
        "--with-editable",
        "--with-requirements",
        "--extra",
        "--no-extra",
        "--group",
        "--no-group",
        "--only-group",
        "--package",
        "--env-file",
        "--index",
        "--default-index",
        "-i",
        "--index-url",
        "--extra-index-url",
        "-f",
        "--find-links",
        "-C",
        "--config-setting",
        "--exclude-newer",
        "--prerelease",
        "--resolution",
        "-P",
        "--upgrade-package",
        "--upgrade-group",
    }
)
_PY_VALUE_FLAGS = frozenset({"-W", "-X"})
_GIT_VALUE_FLAGS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
_SHELL_BINS = frozenset({"sh", "bash", "zsh", "dash"})
_HEREDOC_OP_RE = re.compile(r"<<(-?)\s*(?:'([^']+)'|\"([^\"]+)\"|\\?([A-Za-z0-9_.-]+))")
_SEP_CHARS = frozenset(";&|()\n")
_HEAD_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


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
        orig = Path(cwd).expanduser()
        cur = orig
        while not cur.exists() and cur != cur.parent:
            cur = cur.parent
        cur = cur.resolve()
    except (OSError, RuntimeError, ValueError):
        return "default"
    if not cur.exists():
        return slug(orig.name) if orig.name else "default"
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
    return slug(orig.name) if orig.name else slug(cur.name)


def resolve_git_head_sha(cwd: str) -> str | None:
    """Resolve the 40-hex HEAD commit SHA for `cwd` (including linked worktrees) without spawning git."""
    if not cwd:
        return None
    try:
        cur = Path(cwd).expanduser()
        while not cur.exists() and cur != cur.parent:
            cur = cur.parent
        cur = cur.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if not cur.exists():
        return None
    if cur.is_file():
        cur = cur.parent

    git_dir: Path | None = None
    common_dir: Path | None = None
    for cand in (cur, *cur.parents):
        dot_git = cand / ".git"
        if dot_git.is_dir():
            git_dir = dot_git
            common_dir = dot_git
            break
        if dot_git.is_file():
            try:
                first = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
                if first.lower().startswith("gitdir:"):
                    raw_gd = first.split(":", 1)[1].strip()
                    gd = Path(raw_gd)
                    git_dir = (cand / gd).resolve() if not gd.is_absolute() else gd.resolve()
                    cd_file = git_dir / "commondir"
                    if cd_file.is_file():
                        raw_cd = cd_file.read_text(encoding="utf-8", errors="replace").strip()
                        if raw_cd:
                            cd = Path(raw_cd)
                            common_dir = (git_dir / cd).resolve() if not cd.is_absolute() else cd.resolve()
                    if common_dir is None:
                        common_dir = git_dir
            except (OSError, IndexError):
                return None
            break

    if git_dir is None:
        return None
    head_file = git_dir / "HEAD"
    try:
        head_raw = head_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if _HEAD_SHA_RE.match(head_raw):
        return head_raw.lower()
    if not head_raw.startswith("ref:"):
        return None
    ref_name = head_raw.split(":", 1)[1].strip()
    if not ref_name or ".." in Path(ref_name).parts:
        return None

    search_dirs = [git_dir]
    if common_dir is not None and common_dir not in search_dirs:
        search_dirs.append(common_dir)
    for d in search_dirs:
        ref_file = d / ref_name
        try:
            if ref_file.is_file():
                sha = ref_file.read_text(encoding="utf-8", errors="replace").strip()
                if _HEAD_SHA_RE.match(sha):
                    return sha.lower()
        except OSError:
            continue

    packed = (common_dir or git_dir) / "packed-refs"
    try:
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line or line.startswith(("#", "^")):
                    continue
                parts = line.split()
                if len(parts) >= 2 and parts[1] == ref_name and _HEAD_SHA_RE.match(parts[0]):
                    return parts[0].lower()
    except OSError:
        pass
    return None


def _has_heredoc_closer(lines: list[str], start_idx: int, delim: str, strip_tabs: bool) -> bool:
    """True if a closing delimiter line exists later in `lines` (prevents phantom heredoc swallowing)."""
    for future in lines[start_idx:]:
        cand = future.lstrip("\t") if strip_tabs else future
        if cand == delim:
            return True
    return False


def _preprocess_shell_cmd(cmd: str) -> str:
    """Strip real heredoc bodies, join unquoted backslash-newline continuations, and strip shell comments."""
    lines = cmd.splitlines()
    out_parts: list[str] = []
    pending_heredocs: list[tuple[str, bool]] = []
    in_sq = False
    in_dq = False

    for line_idx, line in enumerate(lines):
        if pending_heredocs:
            delim, strip_tabs = pending_heredocs[0]
            candidate = line.lstrip("\t") if strip_tabs else line
            if candidate == delim:
                pending_heredocs.pop(0)
            continue

        buf: list[str] = []
        i = 0
        n = len(line)
        continued = False
        arith_depth = 0
        while i < n:
            ch = line[i]
            if in_sq:
                buf.append(ch)
                if ch == "'":
                    in_sq = False
                i += 1
                continue
            if ch == "\\":
                if i + 1 == n:
                    # POSIX line continuation outside single quotes: drop backslash and newline.
                    continued = True
                    break
                buf.append(ch)
                buf.append(line[i + 1])
                i += 2
                continue
            if in_dq:
                buf.append(ch)
                if ch == '"':
                    in_dq = False
                i += 1
                continue
            if ch == "'":
                in_sq = True
                buf.append(ch)
                i += 1
                continue
            if ch == '"':
                in_dq = True
                buf.append(ch)
                i += 1
                continue
            if ch == "$" and i + 2 < n and line[i + 1] == "(" and line[i + 2] == "(":
                arith_depth += 1
                buf.append("$((")
                i += 3
                continue
            if arith_depth > 0 and ch == ")" and i + 1 < n and line[i + 1] == ")":
                arith_depth -= 1
                buf.append("))")
                i += 2
                continue
            if ch == "#" and arith_depth == 0 and (i == 0 or line[i - 1] in " \t;&|()"):
                break
            if ch == "<" and i + 1 < n and line[i + 1] == "<":
                # Consume any `<<<` herestring (or >=3 `<`) whole so `<` #2+#3 never trigger a phantom heredoc.
                if i + 2 < n and line[i + 2] == "<":
                    while i < n and line[i] == "<":
                        buf.append("<")
                        i += 1
                    continue
                if arith_depth == 0:
                    m = _HEREDOC_OP_RE.match(line, i)
                    if m:
                        delim = m.group(2) or m.group(3) or m.group(4) or ""
                        strip_tabs = m.group(1) == "-"
                        if delim and _has_heredoc_closer(lines, line_idx + 1, delim, strip_tabs):
                            pending_heredocs.append((delim, strip_tabs))
                        buf.append(m.group(0))
                        i = m.end()
                        continue
                buf.append("<<")
                i += 2
                continue
            buf.append(ch)
            i += 1

        out_parts.append("".join(buf))
        if not continued:
            out_parts.append("\n")

    return "".join(out_parts)


def _extract_shell_c_inner(tokens: list[str]) -> str | None:
    """If `tokens` executes `sh|bash|zsh ... -c <script>`, return `<script>`, else None."""
    i = _unwrap_prefixes(tokens)
    n = len(tokens)
    if i >= n:
        return None
    if os.path.basename(tokens[i]) not in _SHELL_BINS:
        return None
    j = i + 1
    while j < n and tokens[j].startswith("-") and tokens[j] != "--":
        opt = tokens[j]
        if opt == "-c" or (len(opt) > 2 and not opt.startswith("--") and "c" in opt[1:]):
            return tokens[j + 1] if j + 1 < n else None
        if opt in ("-o", "+o") and j + 1 < n:
            j += 2
        else:
            j += 1
    return None


def _split_segments(cmd: str, *, _depth: int = 0) -> list[list[str]]:
    """Split a shell command into token lists per pipeline/chain/newline/subshell segment."""
    if not cmd or not cmd.strip() or _depth > 3:
        return []
    cleaned = _preprocess_shell_cmd(cmd)
    if not cleaned.strip():
        return []
    try:
        lexer = shlex.shlex(cleaned, posix=True, punctuation_chars=";&|()\n")
        lexer.whitespace_split = True
        lexer.whitespace = " \t\r"
        lexer.commenters = ""
        raw_tokens = list(lexer)
    except ValueError:
        # Unbalanced quotes after heredoc stripping: fall back to coarse operator split.
        return [part.split() for part in _SEG_SPLIT_RE.split(cleaned) if part.strip()]

    segs: list[list[str]] = []
    cur: list[str] = []

    def _flush() -> None:
        nonlocal cur
        while cur and cur[0] == "{":
            cur.pop(0)
        while cur and cur[-1] == "}":
            cur.pop()
        if not cur:
            return
        inner = _extract_shell_c_inner(cur) if _depth < 3 else None
        if inner is not None:
            inner_segs = _split_segments(inner, _depth=_depth + 1)
            if inner_segs:
                segs.extend(inner_segs)
                cur = []
                return
        segs.append(cur)
        cur = []

    for tok in raw_tokens:
        if tok and all(ch in _SEP_CHARS for ch in tok):
            _flush()
            continue
        cur.append(tok)
    _flush()
    return segs


def _unwrap_prefixes(tokens: list[str]) -> int:
    """Advance past env assignments and wrapper commands (`env`, `bgrun`, `caffeinate`, `timeout`, `nice`, `time`, `uv run`)."""
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if _ENV_ASSIGN_RE.match(tok):
            i += 1
            continue
        base = os.path.basename(tok)
        if base in _SIMPLE_WRAPPERS or tok in _CONTROL_KEYWORDS:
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
        if base == "caffeinate":
            i += 1
            while i < n and tokens[i].startswith("-"):
                if tokens[i] in _CAFFEINATE_VALUE_FLAGS and i + 1 < n:
                    i += 2
                else:
                    i += 1
            continue
        if base == "timeout":
            i += 1
            while i < n and tokens[i].startswith("-"):
                flag = tokens[i]
                if "=" in flag:
                    i += 1
                elif flag in _TIMEOUT_VALUE_FLAGS and i + 1 < n:
                    i += 2
                else:
                    i += 1
            if i < n:
                i += 1  # skip positional duration
            continue
        if base == "nice":
            i += 1
            while i < n and tokens[i].startswith("-"):
                if tokens[i] == "-n" and i + 1 < n:
                    i += 2
                else:
                    i += 1
            continue
        if base == "xcrun":
            i += 1
            while i < n and tokens[i].startswith("-"):
                if tokens[i] in _XCRUN_VALUE_FLAGS and i + 1 < n:
                    i += 2
                else:
                    i += 1
            continue
        if base == "bgrun":
            j = i + 1
            found_sep = False
            while j < n:
                if tokens[j] == "--":
                    i = j + 1
                    found_sep = True
                    break
                j += 1
            if found_sep:
                continue
            return n  # e.g. `bgrun --wait name` executes no wrapped command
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
            continue
        break
    return i


def _parse_segment_cli(tokens: list[str]) -> tuple[str, list[str]] | None:
    """Return `(tracked_cli, remaining_args)` if segment executes a tracked CLI, else None."""
    i = _unwrap_prefixes(tokens)
    n = len(tokens)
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


def is_lldb_cmd(cmd: str) -> bool:
    """True when any command-position segment executes `lldb` (ignoring quotes/heredocs/comments)."""
    if not cmd or "lldb" not in cmd.lower():
        return False
    for seg in _split_segments(cmd):
        i = _unwrap_prefixes(seg)
        if i < len(seg) and os.path.basename(seg[i]).lower() in _LLDB_BINS:
            return True
    return False


def _apply_cd_simple(seg: list[str], cwd: str) -> str:
    if not seg or seg[0] != "cd":
        return cwd
    idx = 1
    while idx < len(seg) and seg[idx] in ("-L", "-P", "--"):
        idx += 1
    if idx >= len(seg):
        return cwd
    target = seg[idx]
    if not target or target == "-" or any(ch in target for ch in ("$", "`", "*", "?")):
        return cwd
    try:
        p = Path(target).expanduser()
    except (OSError, RuntimeError, ValueError):
        return cwd
    if p.is_absolute():
        return str(p)
    return str((Path(cwd) / p).resolve()) if cwd else str(p)


def detect_bare_arena_cargo(cmd: str, *, cwd: str = "", workspace_cwd: str = "") -> str | None:
    """Return subcommand (`nextest`/`test`/`clippy`/`build`) if bare `cargo` runs in `arena`, else None."""
    if not cmd or "cargo" not in cmd.lower():
        return None
    eff_cwd = cwd
    for seg in _split_segments(cmd):
        if seg and seg[0] == "cd":
            eff_cwd = _apply_cd_simple(seg, eff_cwd)
            continue
        i = _unwrap_prefixes(seg)
        if i >= len(seg):
            continue
        if os.path.basename(seg[i]) != "cargo":
            continue
        args = seg[i + 1 :]
        if _args_request_help("cargo", args):
            continue
        j = 0
        sub = ""
        while j < len(args):
            tok = args[j]
            if tok.startswith("+"):
                j += 1
                continue
            if tok.startswith("-"):
                if "=" in tok:
                    j += 1
                elif tok in _CARGO_GLOBAL_VALUE_FLAGS and j + 1 < len(args):
                    j += 2
                else:
                    j += 1
                continue
            sub = tok
            break
        if sub not in _ARENA_BARE_CARGO_SUBCMDS:
            continue
        proj = resolve_project_slug(eff_cwd) if eff_cwd else "default"
        if proj != "arena" and workspace_cwd:
            proj = resolve_project_slug(workspace_cwd)
        if proj == "arena":
            return sub
    return None
