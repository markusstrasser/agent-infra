"""doctor check: warn on fseventsd RSS > 4 GB or swap > 16 GB (2026-12-02: 28 GB / 34 GB)."""

from doctor import check_memory_pressure, parse_fseventsd_rss, parse_swap_used

GB = 1 << 30
SYSCTL = "vm.swapusage: total = 11264.00M  used = 10540.88M  free = 723.12M  (encrypted)"
PS = (
    "  412 /usr/libexec/logd\n"
    "29360128 /System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/"
    "FSEvents.framework/Versions/A/Support/fseventsd\n"
)


def _check(swap, fsev):
    [check] = check_memory_pressure(swap, fsev, read=False)
    return check


def test_tonights_readings_warn():
    """POSITIVE CONTROL: the 2026-12-02 readings must warn, naming both causes."""
    check = _check(34 * GB, 28 * GB)
    assert check.status == "warn"
    assert "fseventsd" in check.message and "swap" in check.message


def test_each_threshold_warns_alone():
    assert _check(17 * GB, 1 * GB).status == "warn"
    assert _check(1 * GB, 5 * GB).status == "warn"


def test_healthy_readings_stay_quiet():
    """NEGATIVE CONTROL: a loaded but healthy Mac passes."""
    check = _check(10 * GB, 6 * (1 << 20))
    assert check.status == "pass"


def test_unreadable_values_degrade_loudly():
    check = _check(None, 1 * GB)
    assert check.status == "warn" and "[DEGRADED]" in check.message


def test_parsers_read_real_output_formats():
    assert parse_swap_used(SYSCTL) == int(10540.88 * (1 << 20))
    assert parse_fseventsd_rss(PS) == 29360128 * 1024
    assert parse_fseventsd_rss("  412 /usr/libexec/logd\n") is None
    assert parse_swap_used("garbage") is None
