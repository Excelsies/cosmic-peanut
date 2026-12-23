"""tools.footprint_imports: resident-memory cost of imports, measured in fresh interpreters."""

import sys

import pytest

from tools import footprint_imports as fi

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")


def test_uss_grows_by_about_what_was_touched():
    before = fi.uss_bytes()
    block = bytearray(40 * 1024 * 1024)
    block[::4096] = b"x" * len(block[::4096])  # touch every page
    assert fi.uss_bytes() - before > 30 * 1024 * 1024
    del block


def test_a_cheap_stdlib_import_costs_little_and_is_reported_in_megabytes():
    r = fi.measure_in_fresh_interpreter(["colorsys"])
    assert 0 <= r["delta_mb"] < 5
    assert r["modules_added"] >= 1


def test_cumulative_steps_report_each_group_after_the_previous_ones():
    rows = fi.measure_cumulative(["colorsys", "decimal"])
    assert [r["group"] for r in rows] == ["colorsys", "decimal"]
    assert all("uss_mb" in r and "threads" in r for r in rows)
