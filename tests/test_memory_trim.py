"""tidalviz.memory: handing freed heap memory back to the OS after bursts of native allocation."""

import ctypes
import logging
import sys
import threading
from pathlib import Path

import pytest

from tidalviz import memory


def test_release_free_memory_reports_whether_it_did_anything_and_never_raises():
    assert isinstance(memory.release_free_memory(), bool)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="glibc malloc_trim")
def test_release_free_memory_does_not_grow_the_process():
    blocks = [bytearray(64 * 1024) for _ in range(2000)]
    for b in blocks:
        b[::4096] = bytes(len(b[::4096]))
    keep = blocks[::50]
    del blocks
    before = _rss_kb()
    memory.release_free_memory()
    assert _rss_kb() <= before + 8192  # a trim frees pages; allow for unrelated noise
    del keep


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="glibc malloc_trim")
def test_the_trim_call_is_declared_with_its_real_signature():
    trim = memory._malloc_trim()
    if trim is None:
        pytest.skip("no glibc malloc_trim here")
    assert trim.argtypes == [ctypes.c_size_t] and trim.restype is ctypes.c_int


def test_concurrent_callers_run_exactly_one_trim_and_the_rest_return_at_once(
    monkeypatch: pytest.MonkeyPatch,
):
    started, release = threading.Event(), threading.Event()
    calls: list[int] = []

    def slow_trim(_pad: int) -> int:
        calls.append(1)
        started.set()
        release.wait(5)
        return 1

    monkeypatch.setattr(memory, "_malloc_trim", lambda: slow_trim)
    results: list[bool] = []
    lock = threading.Lock()

    def call() -> None:
        r = memory.release_free_memory()
        with lock:
            results.append(r)

    first = threading.Thread(target=call)
    first.start()
    assert started.wait(3)
    others = [threading.Thread(target=call) for _ in range(3)]
    for t in others:
        t.start()
    for t in others:
        t.join(2)
        assert not t.is_alive()  # they did not wait for the trim in progress
    assert results == [False, False, False]
    release.set()
    first.join(3)
    assert calls == [1] and sorted(results) == [False, False, False, True]


def test_each_trim_logs_its_wall_time_at_debug_level(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    monkeypatch.setattr(memory, "_malloc_trim", lambda: lambda _pad: 1)
    with caplog.at_level(logging.DEBUG, logger="tidalviz.memory"):
        memory.release_free_memory()
    assert any("malloc_trim" in r.message and "ms" in r.message for r in caplog.records)


def test_a_missing_libc_symbol_is_logged_once_at_debug_level(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    def no_lib(name: str) -> None:
        raise OSError("no such library")

    monkeypatch.setattr(memory.sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", no_lib)
    memory._malloc_trim.cache_clear()
    try:
        with caplog.at_level(logging.DEBUG, logger="tidalviz.memory"):
            assert memory.release_free_memory() is False
            assert memory.release_free_memory() is False
        assert len([r for r in caplog.records if "malloc_trim unavailable" in r.message]) == 1
    finally:
        memory._malloc_trim.cache_clear()


def _rss_kb() -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1])
    raise AssertionError
