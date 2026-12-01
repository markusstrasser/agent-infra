"""doctor check: archive recency reads the on-demand run's local success stamp."""

import os
import time

from doctor import check_agentlogs_archive_recency


def _stamp(tmp_path, age_days):
    path = tmp_path / "agentlogs-archive.ok"
    path.write_bytes(b"")
    when = time.time() - age_days * 86400
    os.utime(path, (when, when))
    return path


def test_recent_run_passes(tmp_path):
    [check] = check_agentlogs_archive_recency(_stamp(tmp_path, 3))
    assert check.status == "pass"


def test_stale_run_warns_with_the_command(tmp_path):
    [check] = check_agentlogs_archive_recency(_stamp(tmp_path, 20))
    assert check.status == "warn" and "just agentlogs-archive" in check.message


def test_missing_stamp_warns(tmp_path):
    [check] = check_agentlogs_archive_recency(tmp_path / "absent.ok")
    assert check.status == "warn"
