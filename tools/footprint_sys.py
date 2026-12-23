"""System memory context for a run, and a private cgroup for asking the kernel to reclaim.

`system_memory` snapshots what decides whether resident numbers are trustworthy: MemAvailable,
SwapFree, memory pressure (PSI), the swap in/out counters and the zram device's compression
stats. `regime` turns two snapshots into "was the machine swapping during this run". Resident
PSS/USS fall and anon moves when the kernel reclaims, so runs from different regimes must not be
compared as if they measured the same thing.

The cgroup helpers create one plain, user-owned cgroup directory under the user's own systemd
manager (``user@UID.service/app.slice/footprint-*``): no unit, nothing persistent, removed with
rmdir after the run. Writing ``memory.reclaim`` there asks the kernel to reclaim only that
cgroup's memory (our app), so it never evicts the owner's other programs. No sysctl is touched.
"""

import errno
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

SWAP_PAGES_PER_S = 100.0
PSI_SWAPPING = 2.0


def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def _meminfo_mb(text: str | None, key: str) -> float | None:
    if text is None:
        return None
    for line in text.splitlines():
        if line.startswith(key + ":"):
            return int(line.split()[1]) / 1024
    return None


def _psi(text: str | None, kind: str) -> float | None:
    if text is None:
        return None
    for line in text.splitlines():
        if line.startswith(kind + " "):
            for part in line.split():
                if part.startswith("avg10="):
                    return float(part.split("=")[1])
    return None


def _vmstat(text: str | None, key: str) -> int | None:
    if text is None:
        return None
    for line in text.splitlines():
        k, _, v = line.partition(" ")
        if k == key:
            return int(v)
    return None


def _zram(proc: Path, sysd: Path) -> dict[str, Any] | None:
    swaps = _read(proc / "swaps")
    if swaps is None:
        return None
    for line in swaps.splitlines()[1:]:
        dev = Path(line.split()[0]).name
        if dev.startswith("zram"):
            mm = _read(sysd / "block" / dev / "mm_stat")
            if mm is None:
                return None
            f = [int(x) for x in mm.split()]
            return {
                "device": dev,
                "orig_mb": f[0] / 2**20,
                "compr_mb": f[1] / 2**20,
                "used_mb": f[2] / 2**20,
            }
    return None


def system_memory(proc: Path = Path("/proc"), sysd: Path = Path("/sys")) -> dict[str, Any]:
    mi, psi, vm = (
        _read(proc / "meminfo"),
        _read(proc / "pressure" / "memory"),
        _read(proc / "vmstat"),
    )
    return {
        "mem_available_mb": _meminfo_mb(mi, "MemAvailable"),
        "swap_free_mb": _meminfo_mb(mi, "SwapFree"),
        "swap_total_mb": _meminfo_mb(mi, "SwapTotal"),
        "psi_some_avg10": _psi(psi, "some"),
        "psi_full_avg10": _psi(psi, "full"),
        "pswpin": _vmstat(vm, "pswpin"),
        "pswpout": _vmstat(vm, "pswpout"),
        "zram": _zram(proc, sysd),
    }


def regime(
    before: dict[str, Any], after: dict[str, Any], seconds: float, exclude_pages: int = 0
) -> dict[str, Any]:
    """Was the machine swapping during the run (pages moved, or high memory pressure at either end).

    `exclude_pages` leaves out swap traffic the run caused itself (its own cgroup reclaim), so a
    `hidden-reclaim` run is not flagged because of what it did on purpose."""
    counters = [
        before.get("pswpin"),
        before.get("pswpout"),
        after.get("pswpin"),
        after.get("pswpout"),
    ]
    psi = [v for v in (before.get("psi_some_avg10"), after.get("psi_some_avg10")) if v is not None]
    if any(c is None for c in counters):
        return {"swapping": None, "pswp_per_s": None, "psi_some_avg10_max": max(psi, default=None)}
    pages = (after["pswpin"] - before["pswpin"]) + (after["pswpout"] - before["pswpout"])
    pages = max(pages - exclude_pages, 0)
    rate = pages / seconds if seconds > 0 else 0.0
    peak = max(psi, default=0.0)
    return {
        "swapping": rate > SWAP_PAGES_PER_S or peak >= PSI_SWAPPING,
        "pswp_per_s": rate,
        "psi_some_avg10_max": peak,
        "excluded_pages": exclude_pages,
    }


def cgroup_parent(own_cgroup: str, uid: int) -> str:
    """The user's `app.slice` (relative to the cgroup2 root), derived from our own cgroup path."""
    path = own_cgroup.strip().removeprefix("0::").lstrip("/")
    unit = f"user@{uid}.service"
    if unit not in path:
        raise RuntimeError(f"cannot place a cgroup: {path!r} is not under {unit}")
    return path[: path.index(unit) + len(unit)] + "/app.slice"


def create_cgroup(
    root: Path, parent: str, name: str, required: tuple[str, ...] = ("memory.reclaim",)
) -> Path:
    """Make the cgroup directory and check it has the control files we need; if it does not (the
    memory controller is not enabled for children here, or the kernel lacks `memory.reclaim`), remove
    it again and say so at once rather than failing a minute into a run."""
    cg = root / parent / name
    cg.mkdir()
    missing = [f for f in required if not (cg / f).exists()]
    if missing:
        cg.rmdir()
        raise RuntimeError(
            f"cgroup {parent}/{name} has no {', '.join(missing)}: the memory controller is not "
            "enabled for it, or the kernel (5.19 or newer for memory.reclaim) lacks the feature"
        )
    return cg


def cgroup_swap_pages(cg: Path) -> int | None:
    """How many pages of this cgroup are swapped out now (memory.swap.current), or None."""
    try:
        return int((cg / "memory.swap.current").read_text()) // 4096
    except (OSError, ValueError):
        return None


def exclusion(before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, Any]:
    """Swap pages to leave out of the swapping flag: what our own reclaim caused. The system-wide
    page counters between the two snapshots are capped by how much our cgroup's own swap grew, so
    other programs swapping in that window stay visible."""
    out: dict[str, Any] = {
        "system_pages": 0,
        "cgroup_pages": None,
        "excluded_pages": 0,
        "window_s": None,
    }
    if not before or not after:
        return out
    keys = ("pswpin", "pswpout")
    if any(d.get(k) is None for d in (before, after) for k in keys):
        return out
    system = sum(after[k] - before[k] for k in keys)
    out.update(system_pages=system, window_s=after["t"] - before["t"])
    b, a = before.get("cg_swap_pages"), after.get("cg_swap_pages")
    if b is None or a is None:
        return out  # no cgroup numbers: exclude nothing rather than guess
    out["cgroup_pages"] = max(a - b, 0)
    out["excluded_pages"] = max(min(system, out["cgroup_pages"]), 0)
    return out


def kill_cgroup(cg: Path) -> bool:
    """Kill every process in this cgroup (it can only ever be one we created) via cgroup.kill."""
    try:
        (cg / "cgroup.kill").write_text("1")
    except OSError:
        return False
    return True


def remove_cgroup(
    cg: Path,
    tries: int = 20,
    delay: float = 0.25,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """rmdir the cgroup, retrying while it is busy: "removed", "already-gone" or "busy"."""
    for attempt in range(tries):
        try:
            cg.rmdir()
        except FileNotFoundError:
            return "already-gone"
        except OSError as e:
            if e.errno != errno.EBUSY:
                raise
            if attempt + 1 < tries:
                sleep(delay)
            continue
        return "removed"
    return "busy"


def reclaim(cg: Path, amount: str) -> bool:
    """Ask the kernel to reclaim `amount` (e.g. '256M') from this cgroup only.

    True when it reclaimed everything asked; False when it reclaimed less (EAGAIN: that is not an
    error, the cgroup simply had less to give)."""
    try:
        (cg / "memory.reclaim").write_text(amount)
    except OSError as e:
        if e.errno == errno.EAGAIN:
            return False
        raise
    return True
