#!/usr/bin/env python3
"""Build the agentlogs history store from the zstd snapshot series.

One-time (or repair) backfill for history.db; after it, `just
agentlogs-archive` keeps the store current by appending sessions before
each prune. Snapshots merge newest first, so a session's best-labelled copy
wins (history.py). Each snapshot is decompressed to a staging directory on
the internal disk, merged in bulk mode (search-index triggers off), then
deleted; the index is rebuilt once at the end. Idempotent: a rerun adds
nothing already merged.

The store is built in the staging directory and copied to 2TBPNY once at
the end. The first build (2026-12-02) wrote straight to 2TBPNY: random
B-tree inserts over USB to a 99%-full SSD ran at ~1,400 small writes/s and
~30 MB/s, and six snapshots plus the index took 2.5 hours. A sequential
copy of the finished file is minutes. (The archive recipe stages its
snapshot on the internal disk for the same reason.) Then run
`agentlogs --db <history> session-roles --yes --archive-root <archive>`.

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


# Upper bound on decompressed size. `zstd -l` reads the whole file over USB
# (~2 min per snapshot); the series' ratios run 2.8-4.8x (2026-12-02).
MAX_RATIO = 5


def _content_size(zst: Path) -> int:
    return zst.stat().st_size * MAX_RATIO


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", required=True, type=Path, help="internal-disk staging dir")
    ap.add_argument("--history-db", type=Path, default=hi.DEFAULT_HISTORY_DB)
    ap.add_argument("--snapshots", nargs="*", default=list(DEFAULT_SNAPSHOTS))
    ap.add_argument("--archive", type=Path, default=ARCHIVE)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    a.stage.mkdir(parents=True, exist_ok=True)
    local = a.stage / "history.db"
    if not a.dry_run and a.history_db.exists() and not local.exists():
        existing = agentlogs.connect(a.history_db)
        existing.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # the main file alone is complete
        existing.close()
        print(f"copying existing {a.history_db} to {local}")
        shutil.copy2(a.history_db, local)
    db = None if a.dry_run else agentlogs.connect(local)
    for i, name in enumerate(a.snapshots, 1):
        zst = a.archive / name
        size = _content_size(zst)
        free = shutil.disk_usage(a.stage).free
        print(f"[{i}/{len(a.snapshots)}] {name}: {size / 2**30:.1f} GiB, stage free {free / 2**30:.1f} GiB")
        if free < size * 1.5:
            print(f"FAIL: dest={a.stage} free={free / 2**30:.1f} GiB need={size * 1.5 / 2**30:.1f} GiB",
                  file=sys.stderr)
            return 1
        if a.dry_run:
            continue
        staged = a.stage / name.removesuffix(".zst")
        subprocess.run(["zstd", "-d", "-q", "-f", str(zst), "-o", str(staged)], check=True)
        try:
            hi.merge_source(db, staged, bulk=True)
        finally:
            staged.unlink(missing_ok=True)
        print(f"  history.db now {local.stat().st_size / 2**30:.1f} GiB")
    if db is not None:
        print("rebuilding the search index")
        hi.finish_bulk(db)
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        n, lo, top = db.execute("SELECT COUNT(*), MIN(start_ts), MAX(start_ts) FROM sessions").fetchone()
        db.close()
        size = local.stat().st_size
        free = shutil.disk_usage(a.history_db.parent).free
        if free < size * 1.1:
            print(f"FAIL: dest={a.history_db.parent} free={free / 2**30:.1f} GiB need={size * 1.1 / 2**30:.1f} GiB; "
                  f"built store left at {local}", file=sys.stderr)
            return 1
        tmp = a.history_db.with_name(a.history_db.name + ".tmp")
        print(f"copying {local} -> {a.history_db}")
        shutil.copy2(local, tmp)
        os.replace(tmp, a.history_db)
        for suffix in ("-wal", "-shm"):
            Path(str(a.history_db) + suffix).unlink(missing_ok=True)
        local.unlink()
        print(f"✓ history.db: {n} sessions, {lo} .. {top}, {size / 2**30:.1f} GiB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
