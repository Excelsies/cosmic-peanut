"""tools.footprint_zero: how much present anonymous memory of a process is all zeros."""

import ctypes
import mmap
import os
import random
import sys
from pathlib import Path

import pytest

from tools import footprint_zero as fz

MB = 1024 * 1024
linux_only = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")


@linux_only
def test_zero_filled_pages_are_counted_apart_from_pages_with_content():
    zeros = bytearray(24 * MB)
    zeros[::4096] = bytes(len(zeros[::4096]))  # write zero to every page: present but all zeros
    data = bytearray(random.Random(1).randbytes(24 * MB))  # present, non-zero
    r = fz.scan_zero_pages(os.getpid())
    assert r["zero_mb"] >= 22  # the 24 MB of zeros (the interpreter has a little more)
    assert r["present_mb"] - r["zero_mb"] >= 22  # the 24 MB of random data
    assert r["pages"] > 0
    assert isinstance(r["top_zero_regions"], list)
    del zeros, data


def _vma_start_containing(addr: int) -> int:
    for line in Path("/proc/self/maps").read_text().splitlines():
        lo, hi = (int(x, 16) for x in line.split()[0].split("-"))
        if lo <= addr < hi:
            return lo
    raise AssertionError(f"{addr:#x} is in no mapping")


@linux_only
def test_top_regions_name_where_the_zero_pages_are():
    # Own the allocation: an anonymous mmap is always its own mapping at a known address. (A
    # bytearray of this size is served by malloc, which after earlier tests have freed big buffers
    # puts it in the brk heap, so which mapping holds it, and how big that is, depends on the run.)
    with mmap.mmap(-1, 16 * MB, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS) as m:
        for off in range(0, 16 * MB, 4096):
            m[off : off + 1] = b"\0"  # write zero to every page: present but all zeros
        addr = ctypes.addressof(ctypes.c_char.from_buffer(m))
        for _ in range(10):  # the scan's own allocations can merge a new mapping into ours:
            vma_start = _vma_start_containing(addr)  # scan again until the layout held still
            top = fz.scan_zero_pages(os.getpid())["top_zero_regions"]
            if _vma_start_containing(addr) == vma_start:
                break
        else:
            raise AssertionError("the mapping layout kept changing under the scan")
    assert top
    assert {"start", "perms", "path", "zero_mb", "present_mb"} <= set(top[0])
    holders = [r for r in top if int(r["start"], 16) == vma_start]
    assert holders, f"no reported region starts at the mapping {vma_start:#x}: {top}"
    assert holders[0]["zero_mb"] >= 16 and holders[0]["perms"] == "rw-p"


def test_a_process_we_cannot_read_gives_a_clear_error():
    with pytest.raises((PermissionError, ProcessLookupError, FileNotFoundError)):
        fz.scan_zero_pages(1)  # init: not ours


@linux_only
def test_the_scan_reads_the_pagemap_in_chunks_and_the_answer_does_not_depend_on_the_chunk_size():
    zeros = bytearray(8 * MB)
    zeros[::4096] = bytes(len(zeros[::4096]))
    big = fz.scan_zero_pages(os.getpid())
    small = fz.scan_zero_pages(os.getpid(), chunk_pages=64)
    assert abs(big["zero_mb"] - small["zero_mb"]) < 2.0  # same process, a moment apart
    assert small["complete"] is True
    del zeros


@linux_only
def test_a_scan_with_a_spent_time_budget_stops_and_says_it_is_partial():
    r = fz.scan_zero_pages(os.getpid(), budget_s=0.0)
    assert r["complete"] is False
    assert r["elapsed_s"] >= 0


@linux_only
def test_a_short_pagemap_read_means_the_mapping_vanished_and_is_skipped(monkeypatch):
    real = fz._pagemap_entries

    def short(pm, lo, n):
        raise fz.struct.error("unpack requires a buffer of 8 bytes")

    monkeypatch.setattr(fz, "_pagemap_entries", short)
    r = fz.scan_zero_pages(os.getpid())
    monkeypatch.setattr(fz, "_pagemap_entries", real)
    assert r["zero_mb"] == 0 and r["vanished_mappings"] > 0


def test_scan_tree_keys_by_role_states_its_coverage_and_skips_a_reused_pid():
    scanned: list[int] = []

    def scan(pid: int, **_k):
        scanned.append(pid)
        return {"zero_mb": 1.0, "present_mb": 2.0}

    starts = {10: 111, 11: 222, 12: 333}
    roles = {10: "host", 11: "web", 12: "network"}
    seen = {10: 111, 11: 999, 12: 333}  # pid 11 is now a different process
    out = fz.scan_tree(roles, seen, scan=scan, start_of=lambda p: starts[p], readable={10})
    assert set(out["by_role"]) == {"host", "web", "network"}
    assert out["by_role"]["host"]["zero_mb"] == 1.0
    assert "reused" in out["by_role"]["web"]["skipped"]
    assert "ptrace" in out["by_role"]["network"]["skipped"]
    assert scanned == [10]  # only the readable, unchanged one was read
    assert "private anonymous" in out["covers"] and "host only" in out["scope"]
