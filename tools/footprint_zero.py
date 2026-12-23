"""Count the all-zero pages among a process's present anonymous memory (Linux, own processes).

The kernel reclaims a present anonymous page that is entirely zero by dropping it (no swap
entry), so such pages are memory the process holds but does not use. Present pages come from
/proc/<pid>/pagemap (bit 63; swapped and untouched pages are never read, so the scan does not fault
anything in), contents from /proc/<pid>/mem. Reading needs ptrace access: our own process, a
descendant, or a process that allowed it (``footprint_app --allow-ptrace``), which only the host
does, so a run scans the host only.

What it covers: private anonymous mappings (inode 0, not shared). Copy-on-written data/bss pages
inside file-backed mappings are not counted. The pagemap is read in chunks and the scan has a time
budget (it runs in the sampling loop, so a tick it delays is recorded by the caller).
"""

import struct
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, BinaryIO

PAGE = 4096
ZERO = bytes(PAGE)
CHUNK_PAGES = 4096  # 32 KiB of pagemap per read
BUDGET_S = 5.0
_PRESENT = 1 << 63
_FILE_OR_SHARED = 1 << 61  # file-page or shared-anon
COVERS = (
    "present private anonymous pages (mappings with inode 0, not shared); copy-on-written pages in "
    "file-backed mappings are not counted"
)
SCOPE = "host only: the web and network processes do not allow ptrace, so they are not scanned"


def _anon_private_maps(pid: int) -> list[tuple[int, int, str, str]]:
    out: list[tuple[int, int, str, str]] = []
    for line in Path(f"/proc/{pid}/maps").read_text().splitlines():
        parts = line.split(None, 5)
        perms = parts[1]
        path = parts[5].strip() if len(parts) > 5 else ""
        inode = parts[4]
        if (
            perms[0] != "r"
            or perms[3] != "p"
            or inode != "0"
            or path.startswith(("[vvar", "[vsys"))
        ):
            continue  # unreadable, shared, or file-backed
        lo, hi = (int(x, 16) for x in parts[0].split("-"))
        out.append((lo, hi, perms, path))
    return out


def _pagemap_entries(pm: BinaryIO, first_page: int, n: int) -> tuple[int, ...]:
    pm.seek(first_page * 8)
    return struct.unpack(f"{n}Q", pm.read(n * 8))  # struct.error on a short read (vanished)


def scan_zero_pages(
    pid: int, top: int = 10, chunk_pages: int = CHUNK_PAGES, budget_s: float = BUDGET_S
) -> dict[str, Any]:
    t0 = time.monotonic()
    zero_pages = present_pages = vanished = 0
    complete = True
    regions: list[dict[str, Any]] = []
    with (
        open(f"/proc/{pid}/pagemap", "rb") as pm,
        open(f"/proc/{pid}/mem", "rb", buffering=0) as mem,
    ):
        for lo, hi, perms, path in _anon_private_maps(pid):
            if time.monotonic() - t0 >= budget_s:
                complete = False
                break
            z = p = 0
            total = (hi - lo) // PAGE
            for start in range(0, total, chunk_pages):
                n = min(chunk_pages, total - start)
                try:
                    entries = _pagemap_entries(pm, lo // PAGE + start, n)
                except (struct.error, OSError):
                    vanished += 1  # the mapping went away between listing it and reading it
                    break
                for i, e in enumerate(entries):
                    if not e & _PRESENT or e & _FILE_OR_SHARED:
                        continue
                    p += 1
                    try:
                        mem.seek(lo + (start + i) * PAGE)
                        if mem.read(PAGE) == ZERO:
                            z += 1
                    except OSError:
                        p -= 1  # vanished while we looked
                if time.monotonic() - t0 >= budget_s:
                    complete = False
                    break
            zero_pages += z
            present_pages += p
            if z:
                regions.append(
                    {
                        "start": hex(lo),
                        "perms": perms,
                        "path": path,
                        "zero_mb": z * PAGE / 2**20,
                        "present_mb": p * PAGE / 2**20,
                    }
                )
            if not complete:
                break
    regions.sort(key=lambda r: -r["zero_mb"])
    return {
        "pages": present_pages,
        "present_mb": present_pages * PAGE / 2**20,
        "zero_mb": zero_pages * PAGE / 2**20,
        "top_zero_regions": regions[:top],
        "complete": complete,
        "elapsed_s": time.monotonic() - t0,
        "vanished_mappings": vanished,
    }


def scan_tree(
    roles: Mapping[int, str],
    seen: Mapping[int, int],
    *,
    scan: Callable[..., dict[str, Any]] = scan_zero_pages,
    start_of: Callable[[int], int],
    readable: set[int],
) -> dict[str, Any]:
    """Scan what may be read, keyed by role, saying what was skipped and why. A pid whose start
    time changed since the run saw it is another process and is never read."""
    by_role: dict[str, Any] = {}
    for pid, role in roles.items():
        key = role if role not in by_role else f"{role}:{pid}"
        if seen.get(pid) != start_of(pid):
            by_role[key] = {"skipped": "pid reused: its start time changed since the run saw it"}
        elif pid not in readable:
            by_role[key] = {"skipped": "no ptrace permission (only the host allows it)"}
        else:
            try:
                by_role[key] = scan(pid)
            except OSError as e:
                by_role[key] = {"skipped": f"{type(e).__name__}: {e}"}
    return {"by_role": by_role, "covers": COVERS, "scope": SCOPE}
