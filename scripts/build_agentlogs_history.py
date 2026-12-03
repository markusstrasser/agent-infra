#!/usr/bin/env python3
"""Build the agentlogs history store from the zstd snapshot series.

One-time (or repair) backfill for history.db; after it, `just
agentlogs-archive` keeps the store current by appending sessions before
each prune. Snapshots merge newest first, so a session's best-labelled copy
wins (history.py). Each snapshot is decompressed to a staging directory on
the internal disk, merged in bulk mode (search-index triggers off), then
deleted; the index is rebuilt once at the end. Idempotent: a rerun adds
nothing already merged.

  uv run python3 scripts/build_agentlogs_history.py --stage DIR [--dry-run]
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("PYTHONUNBUFFERED", "1")

import agentlogs
from agentlogs import history as hi

ARCHIVE = Path("/Volumes/2TBPNY/agentlogs-archive")
# Snapshots whose sessions the live store or a newer snapshot already holds
# are skipped: the live window starts 2026-11-02 and the 2026-11-18 snapshot
# reaches back to 2026-10-19 (checked 2026-12-02).
DEFAULT_SNAPSHOTS = (
    "agentlogs-2026-11-18.db.zst",
    "agentlogs-2026-10-24.db.zst",
    "agentlogs-2026-09-27.db.zst",
    "agentlogs-2026-09-02.db.zst",
    "agentlogs-2026-08-04.db.zst",
    "agentlogs-2026-07-05.db.zst",
)


def _content_size(zst: Path) -> int:
    out = subprocess.run(["zstd", "-lv", str(zst)], capture_output=True, text=True, check=True).stdout
    for line in out.splitlines():
        if line.strip().startswith("Decompressed Size:"):
            # "Decompressed Size: 8.30 GiB (8912896000 B)"
            return int(line.split("(")[1].split()[0])
    raise RuntimeError(f"no content size in zstd -lv for {zst}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", required=True, type=Path, help="internal-disk staging dir")
    ap.add_argument("--history-db", type=Path, default=hi.DEFAULT_HISTORY_DB)
    ap.add_argument("--snapshots", nargs="*", default=list(DEFAULT_SNAPSHOTS))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    a.stage.mkdir(parents=True, exist_ok=True)
    db = None if a.dry_run else agentlogs.connect(a.history_db)
    for i, name in enumerate(a.snapshots, 1):
        zst = ARCHIVE / name
        size = _content_size(zst)
        free = shutil.disk_usage(a.stage).free
        print(f"[{i}/{len(a.snapshots)}] {name}: {size / 2**30:.1f} GiB, stage free {free / 2**30:.1f} GiB")
        if free < size * 1.5:
            print(f"FAIL: dest={a.stage} free={free / 2**30:.1f} GiB need={size * 1.5 / 2**30:.1f} GiB",
                  file=sys.stderr)
            return 1
        hist_free = shutil.disk_usage(a.history_db.parent).free
        if hist_free < 10 * 2**30:
            print(f"FAIL: history volume free {hist_free / 2**30:.1f} GiB < 10 GiB", file=sys.stderr)
            return 1
        if a.dry_run:
            continue
        staged = a.stage / name.removesuffix(".zst")
        subprocess.run(["zstd", "-d", "-q", "-f", str(zst), "-o", str(staged)], check=True)
        try:
            hi.merge_source(db, staged, bulk=True)
        finally:
            staged.unlink(missing_ok=True)
        print(f"  history.db now {a.history_db.stat().st_size / 2**30:.1f} GiB")
    if db is not None:
        print("rebuilding the search index")
        hi.finish_bulk(db)
        n, lo, top = db.execute("SELECT COUNT(*), MIN(start_ts), MAX(start_ts) FROM sessions").fetchone()
        print(f"✓ history.db: {n} sessions, {lo} .. {top}, {a.history_db.stat().st_size / 2**30:.1f} GiB")
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
