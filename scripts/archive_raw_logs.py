#!/usr/bin/env python3
"""archive_raw_logs.py — relocate OLD raw agent session logs to external storage.

The agentlogs indexer cost is O(all raw files): every 2h it globs + stats the
ENTIRE session corpus (~9k files across claude/codex/cursor) to find what changed
— even though unchanged files are cheap-skipped from re-reading. As the corpus
grows the enumeration alone blows the --max-run-seconds=600 budget (exit 75,
'HARD run deadline exceeded'), and the raw logs (~8 GB) crowd a tight main disk.

The DB (agentlogs.db) is DERIVED — it already holds every indexed session, so
moving an already-indexed raw file does NOT lose queryable data, and the indexer
re-globs discover_sources() each run so a moved file is simply not re-discovered
(no error). This relocates raw files older than --keep-days to the external SSD,
preserving structure + mtime, REVERSIBLY (--restore reads the manifest).

This is NOT `agentlogs prune` — that deletes DB rows (searchable history). This
touches only raw files on disk and keeps the DB fully intact.

  dry-run (default):  uv run python3 scripts/archive_raw_logs.py
  apply:              uv run python3 scripts/archive_raw_logs.py --apply
  one vendor:         uv run python3 scripts/archive_raw_logs.py --vendor claude --apply
  restore:            uv run python3 scripts/archive_raw_logs.py --restore --apply
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import time
from collections.abc import Sequence
from pathlib import Path

from agentlogs.vendors import raw_log_vendors

HOME = Path.home()
DEFAULT_DEST = Path("/Volumes/2TBPNY/agentlogs-archive")
DEFAULT_DB = HOME / ".claude" / "agentlogs.db"
DEFAULT_KEEP_DAYS = 14
MANIFEST_NAME = "archive-manifest.jsonl"

# Canonical vendor -> (base dir, adapter globs) registry lives in agentlogs.vendors.
VENDORS: dict[str, tuple[Path, tuple[str, ...]]] = raw_log_vendors()


def _ok(m): print(f"  ✓ {m}")
def _fail(m): print(f"  ✗ {m}")
def _header(s): print(f"\n[{s}]")


def _human(n: int) -> str:
    f = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if f < 1024 or unit == "TB":
            return f"{f:.1f}{unit}"
        f /= 1024
    return f"{f:.1f}TB"


def _preflight(dest: Path, need_bytes: int) -> bool:
    """disk-preflight rule: dest mounted + free >= 1.5x payload, else abort."""
    mount = dest
    while not mount.exists() and mount != mount.parent:
        mount = mount.parent
    if not str(mount).startswith("/Volumes/") and dest.anchor == "/Volumes":
        _fail(f"external volume not mounted: {dest} (is the SSD plugged in?)")
        return False
    try:
        usage = shutil.disk_usage(mount)
    except OSError as e:
        _fail(f"cannot stat dest volume {mount}: {e}")
        return False
    need = int(need_bytes * 1.5)
    if usage.free < need:
        _fail(f"dest={dest} free={_human(usage.free)} need={_human(need)} (1.5x payload) — abort")
        return False
    _ok(f"preflight: dest={dest} free={_human(usage.free)} need={_human(need)}")
    return True


def _load_indexed_paths(db_paths: Sequence[Path]) -> set[str] | None:
    """Load all indexed source paths from existing live/history SQLite DBs.

    Returns None if no database could be read (fail closed so unindexed
    transcripts are never removed when the index cannot be verified).
    """
    indexed: set[str] = set()
    readable = 0
    for db in db_paths:
        if not db.is_file():
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
            try:
                indexed.update(
                    row[0] for row in con.execute("SELECT path FROM sources")
                )
            finally:
                con.close()
            readable += 1
        except sqlite3.Error as exc:
            _fail(f"cannot read index DB {db}: {exc}")
            return None
    return indexed if readable > 0 else None


def _is_indexed(vendor: str, src: Path, indexed: set[str]) -> bool:
    """True when `src` is represented in agentlogs.db / history.db `sources`.

    Codex compresses older rollouts in place from `.jsonl` to `.jsonl.zst`
    after indexing, so `sources.path` records the pre-compression `.jsonl` path.
    Antigravity indexes `transcript.jsonl` while archiving its sibling
    `transcript_full.jsonl` alongside it.
    """
    s = str(src)
    if s in indexed:
        return True
    if vendor == "codex" and src.name.endswith(".jsonl.zst"):
        if s.removesuffix(".zst") in indexed:
            return True
    if vendor == "agy" and src.name == "transcript_full.jsonl":
        if str(src.with_name("transcript.jsonl")) in indexed:
            return True
    return False


def _candidates(vendor: str, keep_days: float) -> list[Path]:
    base, patterns = VENDORS[vendor]
    if not base.is_dir():
        return []
    globs = (patterns,) if isinstance(patterns, str) else patterns
    cutoff = time.time() - keep_days * 86400
    seen: set[Path] = set()
    out: list[Path] = []
    for pattern in globs:
        for p in base.glob(pattern):
            if p in seen:
                continue
            try:
                if p.is_file() and p.stat().st_mtime < cutoff:
                    seen.add(p)
                    out.append(p)
            except OSError:
                continue
    out.sort()
    return out


def _filter_indexed(
    vendor: str, files: list[Path], indexed: set[str] | None
) -> tuple[list[Path], list[Path]]:
    """Split candidate files into (eligible, skipped_unindexed)."""
    if indexed is None:
        return files, []
    eligible: list[Path] = []
    unindexed: list[Path] = []
    for src in files:
        if _is_indexed(vendor, src, indexed):
            eligible.append(src)
        else:
            unindexed.append(src)
    return eligible, unindexed


def _archive_vendor(
    vendor: str,
    keep_days: float,
    dest: Path,
    apply: bool,
    manifest_fh,
    files: list[Path] | None = None,
) -> tuple[int, int]:
    base, _ = VENDORS[vendor]
    if files is None:
        files = _candidates(vendor, keep_days)
    moved, bytes_moved = 0, 0
    for src in files:
        rel = src.relative_to(base)
        dst = dest / vendor / rel
        try:
            size = src.stat().st_size
            mtime = src.stat().st_mtime
        except OSError:
            continue
        if not apply:
            moved += 1
            bytes_moved += size
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        # Idempotent: if an equal-size copy already exists, treat as archived.
        if not (dst.exists() and dst.stat().st_size == size):
            shutil.copy2(src, dst)  # copy2 preserves mtime — restore stays indexer-correct
            if dst.stat().st_size != size:
                _fail(f"size mismatch after copy, NOT removing src: {src}")
                dst.unlink(missing_ok=True)
                continue
        src.unlink()
        manifest_fh.write(json.dumps({
            "ts": time.time(), "vendor": vendor,
            "src": str(src), "dst": str(dst), "size": size, "mtime": mtime,
        }) + "\n")
        manifest_fh.flush()
        moved += 1
        bytes_moved += size
    return moved, bytes_moved


def _restore(dest: Path, apply: bool, vendor_filter: str | None) -> int:
    manifest = dest / MANIFEST_NAME
    if not manifest.exists():
        _fail(f"no manifest at {manifest} — nothing to restore")
        return 1
    restored = 0
    for line in manifest.read_text().splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if vendor_filter and rec["vendor"] != vendor_filter:
            continue
        dst, src = Path(rec["dst"]), Path(rec["src"])
        if not dst.exists():
            continue
        if src.exists():  # already back (or a newer session reused the path) — don't clobber
            continue
        if apply:
            src.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, src)
        restored += 1
    print(f"\n{'restored' if apply else 'would restore'} {restored} files from {dest}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--keep-days", type=float, default=DEFAULT_KEEP_DAYS,
                    help=f"keep raw files newer than N days on main disk (default {DEFAULT_KEEP_DAYS})")
    ap.add_argument("--dest", type=Path, default=DEFAULT_DEST, help=f"archive root (default {DEFAULT_DEST})")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB,
                    help=f"agentlogs SQLite index to verify before moving (default {DEFAULT_DB})")
    ap.add_argument("--allow-unindexed", action="store_true",
                    help="skip agentlogs.db index-presence verification (unsafe for live unindexed logs)")
    ap.add_argument("--vendor", choices=[*VENDORS, "all"], default="all")
    ap.add_argument("--apply", action="store_true", help="actually move (default: dry-run)")
    ap.add_argument("--restore", action="store_true", help="copy archived files back from the manifest")
    args = ap.parse_args(argv)

    vendors = list(VENDORS) if args.vendor == "all" else [args.vendor]

    if args.restore:
        return _restore(args.dest, args.apply, None if args.vendor == "all" else args.vendor)

    indexed: set[str] | None = None
    if not args.allow_unindexed:
        db_paths = [args.db]
        history_db = args.dest / "history.db"
        if history_db.is_file():
            db_paths.append(history_db)
        indexed = _load_indexed_paths(db_paths)
        if indexed is None:
            _fail(f"cannot verify index presence (checked {', '.join(str(p) for p in db_paths)}) — abort")
            return 1

    _header(f"{'ARCHIVE' if args.apply else 'DRY-RUN'} raw logs older than {args.keep_days}d → {args.dest}")
    plan: dict[str, list[Path]] = {}
    skipped: dict[str, list[Path]] = {}
    for v in vendors:
        eligible, unindexed = _filter_indexed(v, _candidates(v, args.keep_days), indexed)
        plan[v] = eligible
        skipped[v] = unindexed
    payload = sum(sum(p.stat().st_size for p in fs if p.exists()) for fs in plan.values())
    for v, fs in plan.items():
        vb = sum(p.stat().st_size for p in fs if p.exists())
        skip_note = f"  (skipped {len(skipped[v])} unindexed)" if skipped[v] else ""
        print(f"  {v:8} {len(fs):>5} files  {_human(vb)}{skip_note}")
    total_skipped = sum(len(fs) for fs in skipped.values())
    skip_total_note = f"  (skipped {total_skipped} unindexed)" if total_skipped else ""
    print(f"  {'TOTAL':8} {sum(len(fs) for fs in plan.values()):>5} files  {_human(payload)}{skip_total_note}")
    if payload == 0:
        _ok("nothing older than the threshold — noop")
        return 0

    if not args.apply:
        print("\n(dry-run — re-run with --apply to move)")
        return 0

    if not _preflight(args.dest, payload):
        return 1
    args.dest.mkdir(parents=True, exist_ok=True)
    total_files, total_bytes = 0, 0
    with (args.dest / MANIFEST_NAME).open("a") as mf:
        for v in vendors:
            n, b = _archive_vendor(v, args.keep_days, args.dest, True, mf, files=plan[v])
            _ok(f"{v}: archived {n} files ({_human(b)})")
            total_files += n
            total_bytes += b
    _ok(f"done: {total_files} files, {_human(total_bytes)} reclaimed → {args.dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
