"""Keeping freed heap memory from staying resident. Linux/glibc only.

glibc gives threads their own malloc arenas (up to 8 per core), and keeps what a thread freed in
its arena. The host has many short-lived requests served by many threads, so each page load left
more free memory resident (NOTES.md, "Free memory when hidden"). `limit_arenas` has them share
four: fewer keep less, but with two, threads held each other up while pages came back from swap, and
analysis skipped hops. `release_free_memory` (`malloc_trim(0)`) returns the free pages of every
arena, after a burst such as the library scan or the end of the web process. Only one trim runs at a
time: it takes each arena's lock in turn, so concurrent callers return at once instead of stacking
up.
"""

import ctypes
import functools
import logging
import os
import sys
import threading
import time
from collections.abc import Mapping

log = logging.getLogger(__name__)
_TRIM_LOCK = threading.Lock()
M_ARENA_MAX = -8  # <malloc.h>
ARENA_MAX = 4


def limit_arenas(environ: Mapping[str, str] = os.environ) -> bool:
    """Have all threads share `ARENA_MAX` arenas; True when applied. Call before threads start:
    arenas that exist are kept. The user's own glibc setting wins."""
    if not sys.platform.startswith("linux"):
        return False
    if "MALLOC_ARENA_MAX" in environ or "glibc.malloc.arena_max" in environ.get(
        "GLIBC_TUNABLES", ""
    ):
        return False
    try:
        mallopt = ctypes.CDLL("libc.so.6").mallopt
    except (OSError, AttributeError) as e:  # not glibc
        log.warning("cannot limit malloc arenas (%s): memory use will be higher", e)
        return False
    if mallopt(M_ARENA_MAX, ARENA_MAX) != 1:  # int mallopt(int, int): 1 is success
        log.warning("glibc refused to limit malloc arenas: memory use will be higher")
        return False
    return True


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
