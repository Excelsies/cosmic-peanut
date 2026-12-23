"""Giving freed heap memory back to the operating system.

glibc keeps what a thread freed in that thread's arena, so a burst of native allocation on a few
worker threads (the library scan's GStreamer discoverers) leaves tens of megabytes resident long
after it ended. `malloc_trim(0)` returns the free pages of every arena. Linux/glibc only; anywhere
else it does nothing. Only one trim runs at a time: it takes each arena's lock in turn, so
concurrent callers (several scan workers going idle together) return at once instead of stacking up.
"""

import ctypes
import functools
import logging
import sys
import threading
import time

log = logging.getLogger(__name__)
_TRIM_LOCK = threading.Lock()


@functools.cache
def _malloc_trim() -> "ctypes._NamedFuncPointer | None":  # pyright: ignore[reportPrivateUsage]
    if not sys.platform.startswith("linux"):
        return None
    try:
        trim = ctypes.CDLL("libc.so.6").malloc_trim
    except (OSError, AttributeError) as e:  # not glibc
        log.debug("malloc_trim unavailable (%s): freed heap memory is not handed back", e)
        return None
    trim.argtypes = [ctypes.c_size_t]  # int malloc_trim(size_t pad)
    trim.restype = ctypes.c_int
    return trim


def release_free_memory() -> bool:
    """Trim every malloc arena; True when the allocator released something. False too when
    another trim is already running (this call does nothing and does not wait)."""
    trim = _malloc_trim()
    if trim is None or not _TRIM_LOCK.acquire(blocking=False):
        return False
    try:
        t0 = time.perf_counter()
        released = bool(trim(0))
        log.debug(
            "malloc_trim took %.1f ms (released: %s)", (time.perf_counter() - t0) * 1000, released
        )
        return released
    finally:
        _TRIM_LOCK.release()
