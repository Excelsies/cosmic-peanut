"""Linux /proc readers and series maths for tools.footprint.

Pure parsing is separated from reading so it is testable from fixture strings. Everything that
touches /proc takes a ``proc`` root (default ``/proc``). Importing this module is safe on macOS;
only the readers need Linux.
"""

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

PROC = Path("/proc")
KB = 1024
_HEADER = re.compile(r"^([0-9a-f]+)-([0-9a-f]+) (\S{4}) \S+ \S+ \d+\s*(.*)$")
_GPU_LIB = re.compile(
    r"(nvidia|/libEGL|/libGLES|/libGLX|/libGL\.|/libGLdispatch|libgbm|/dri/|mesa|vulkan|libcuda|libdrm)"
)
_THREAD_STACK_KB = (8000, 8200)  # glibc's default 8 MiB thread stack, after a one-page guard VMA


@dataclass(frozen=True, slots=True)
class Rollup:
    rss: int
    pss: int
    uss: int  # Private_Clean + Private_Dirty
    pss_anon: int
    pss_file: int
    pss_shmem: int
    swap_pss: int
    lazyfree: int = 0
    anonymous: int = 0
    anon_huge: int = 0
    pss_dirty: int = 0
    swap: int = 0


@dataclass(frozen=True, slots=True)
class Mapping:
    start: int
    end: int
    perms: str
    path: str  # "" for anonymous
    size: int = 0
    rss: int = 0
    pss: int = 0
    private: int = 0
    swap: int = 0  # SwapPss


@dataclass(frozen=True, slots=True)
class Stat:
    comm: str
    state: str
    ppid: int
    ticks: int  # utime + stime
    threads: int
    start: int = (
        0  # field 22: start time in clock ticks since boot (identifies a process across pid reuse)
    )


@dataclass(frozen=True, slots=True)
class ProcSample:
    role: str
    comm: str
    ticks: int
    threads: int
    rss: int
    pss: int
    uss: int
    vol: int  # voluntary context switches
    invol: int
    pss_anon: int = 0
    pss_file: int = 0
    pss_shmem: int = 0
    lazyfree: int = 0
    anon_huge: int = 0
    pss_dirty: int = 0
    anonymous: int = 0
    swap_plain: int = 0  # the Swap line (not proportional)
    swap: int = 0  # SwapPss: this process's share of pages that were swapped out (zram here)


@dataclass(frozen=True, slots=True)
class Sample:
    t: float  # seconds since the run started
    procs: dict[int, ProcSample] = field(default_factory=dict)


def _kb_fields(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, rest = line.partition(":")
        parts = rest.split()
        if sep and len(parts) == 2 and parts[1] == "kB" and parts[0].isdigit():
            out[key] = int(parts[0]) * KB
    return out


def parse_rollup(text: str) -> Rollup:
    f = _kb_fields(text)
    if "Pss" not in f:
        raise ValueError("no Pss line in smaps_rollup")
    return Rollup(
        rss=f["Rss"],
        pss=f["Pss"],
        uss=f.get("Private_Clean", 0) + f.get("Private_Dirty", 0),
        pss_anon=f.get("Pss_Anon", 0),
        pss_file=f.get("Pss_File", 0),
        pss_shmem=f.get("Pss_Shmem", 0),
        swap_pss=f.get("SwapPss", 0),
        lazyfree=f.get("LazyFree", 0),
        anonymous=f.get("Anonymous", 0),
        anon_huge=f.get("AnonHugePages", 0),
        pss_dirty=f.get("Pss_Dirty", 0),
        swap=f.get("Swap", 0),
    )


def parse_smaps(text: str) -> list[Mapping]:
    out: list[Mapping] = []
    cur: dict[str, int] = {}
    head: tuple[int, int, str, str] | None = None

    def flush() -> None:
        if head is not None:
            out.append(
                Mapping(
                    head[0],
                    head[1],
                    head[2],
                    head[3],
                    size=cur.get("Size", 0),
                    rss=cur.get("Rss", 0),
                    pss=cur.get("Pss", 0),
                    private=cur.get("Private_Clean", 0) + cur.get("Private_Dirty", 0),
                    swap=cur.get("SwapPss", 0),
                )
            )

    for line in text.splitlines():
        m = _HEADER.match(line)
        if m:
            flush()
            head = (int(m[1], 16), int(m[2], 16), m[3], m[4].strip())
            cur = {}
            continue
        key, sep, rest = line.partition(":")
        parts = rest.split()
        if sep and len(parts) == 2 and parts[1] == "kB" and parts[0].isdigit():
            cur[key] = int(parts[0]) * KB
    flush()
    return out


def classify(m: Mapping, prev: Mapping | None) -> str:
    """The mapping class a mapping's memory is charged to (the class names are the report's)."""
    p = m.path
    if p == "[heap]":
        return "anon_heap"
    if p == "[stack]":
        return "main_stack"
    if p.startswith("[v"):
        return "special"
    if p.startswith(("/dev/nvidia", "/dev/dri", "/drm", "/dmabuf")):
        return "gpu_device"
    if p.startswith(("/dev/shm", "/memfd:", "/SYSV")):
        return "shm"
    if p:
        if _GPU_LIB.search(p):
            return "gpu_lib"
        return "lib_file" if ".so" in p or "x" in m.perms else "file_other"
    lo, hi = _THREAD_STACK_KB
    guarded = prev is not None and prev.perms == "---p" and prev.size <= 64 * KB
    if m.perms == "rw-p" and lo * KB <= m.size <= hi * KB and guarded:
        return "thread_stack"
    return "anon_heap"


def pss_by_class(maps: Sequence[Mapping]) -> dict[str, int]:
    out: dict[str, int] = {}
    prev: Mapping | None = None
    for m in maps:
        c = classify(m, prev)
        out[c] = out.get(c, 0) + m.pss
        prev = m
    return out


def swap_by_class(maps: Sequence[Mapping]) -> dict[str, int]:
    """SwapPss (pages swapped out) charged to the same classes as `pss_by_class`."""
    out: dict[str, int] = {}
    prev: Mapping | None = None
    for m in maps:
        if m.swap:
            c = classify(m, prev)
            out[c] = out.get(c, 0) + m.swap
        prev = m
    return out


def parse_stat(text: str) -> Stat:
    """From a /proc/<pid>/stat line; comm may hold spaces or ')'."""
    comm = text[text.index("(") + 1 : text.rindex(")")]
    f = text[text.rindex(")") + 2 :].split()
    return Stat(
        comm, f[0], int(f[1]), int(f[11]) + int(f[12]), int(f[17]), int(f[19]) if len(f) > 19 else 0
    )


def parse_pmon(text: str) -> dict[int, int]:
    """Framebuffer MB per pid from `nvidia-smi pmon -c 1 -s m`; rows with no number are skipped."""
    out: dict[int, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if line.startswith("#") or len(parts) < 4 or not parts[1].isdigit():
            continue
        if parts[3].isdigit():
            out[int(parts[1])] = int(parts[3])
    return out


def role_of(comm: str, *, is_root: bool) -> str:
    if is_root:
        return "host"
    if comm.startswith("WebKitWebPro"):
        return "web"
    if comm.startswith("WebKitNetwork"):
        return "network"
    if comm.startswith("WebKitGPU"):
        return "gpu"
    if comm == "bwrap":
        return "sandbox"
    if comm.startswith("xdg-dbus-proxy"):
        return "dbus_proxy"
    return "other"


def _read(path: Path) -> str:
    return path.read_text(errors="replace")


def descendants(root: int, proc: Path = PROC) -> list[int]:
    """`root` and every process below it (by ppid), sorted by pid; [] when root is gone."""
    children: dict[int, list[int]] = {}
    alive: set[int] = set()
    for d in proc.iterdir():
        if not d.name.isdigit():
            continue
        try:
            st = parse_stat(_read(d / "stat"))
        except (OSError, ValueError, IndexError):  # exited while we scanned
            continue
        pid = int(d.name)
        alive.add(pid)
        children.setdefault(st.ppid, []).append(pid)
    if root not in alive:
        return []
    out, todo = [], [root]
    while todo:
        pid = todo.pop()
        out.append(pid)
        todo.extend(children.get(pid, ()))
    return sorted(out)


def thread_ticks(pid: int, proc: Path = PROC) -> dict[int, tuple[str, int]]:
    """tid -> (thread name, utime + stime ticks) for every thread of `pid`."""
    out: dict[int, tuple[str, int]] = {}
    for t in (proc / str(pid) / "task").iterdir():
        try:
            st = parse_stat(_read(t / "stat"))
        except (OSError, ValueError, IndexError):
            continue
        out[int(t.name)] = (st.comm, st.ticks)
    return out


def _ctx_switches(status: str) -> tuple[int, int]:
    vol = invol = 0
    for line in status.splitlines():
        if line.startswith("voluntary_ctxt_switches:"):
            vol = int(line.split()[1])
        elif line.startswith("nonvoluntary_ctxt_switches:"):
            invol = int(line.split()[1])
    return vol, invol


def read_proc(pid: int, root_pid: int, proc: Path = PROC) -> ProcSample | None:
    """One process's sample, or None if it exited (or its smaps_rollup is unreadable)."""
    d = proc / str(pid)
    try:
        st = parse_stat(_read(d / "stat"))
        r = parse_rollup(_read(d / "smaps_rollup"))
        vol, invol = _ctx_switches(_read(d / "status"))
    except (OSError, ValueError, IndexError):
        return None
    return ProcSample(
        role=role_of(st.comm, is_root=pid == root_pid),
        comm=st.comm,
        ticks=st.ticks,
        threads=st.threads,
        rss=r.rss,
        pss=r.pss,
        uss=r.uss,
        vol=vol,
        invol=invol,
        swap=r.swap_pss,
        pss_anon=r.pss_anon,
        pss_file=r.pss_file,
        pss_shmem=r.pss_shmem,
        lazyfree=r.lazyfree,
        anon_huge=r.anon_huge,
        pss_dirty=r.pss_dirty,
        anonymous=r.anonymous,
        swap_plain=r.swap,
    )


def read_classes(pid: int, proc: Path = PROC) -> dict[str, int] | None:
    try:
        maps = parse_smaps(_read(proc / str(pid) / "smaps"))
        return {**pss_by_class(maps), **{f"swap:{k}": v for k, v in swap_by_class(maps).items()}}
    except OSError:
        return None


def clk_tck() -> int:
    return os.sysconf("SC_CLK_TCK")


# ---- series maths ------------------------------------------------------------------------------


def slope_per_min(ts: Sequence[float], ys: Sequence[float]) -> float:
    """Least-squares slope of ys against ts (seconds), in units of ys per minute."""
    n = len(ts)
    if n < 2:
        return 0.0
    mt, my = sum(ts) / n, sum(ys) / n
    den = sum((t - mt) ** 2 for t in ts)
    if den == 0:
        return 0.0
    return 60.0 * sum((t - mt) * (y - my) for t, y in zip(ts, ys, strict=True)) / den


def cpu_over(samples: Sequence[Sample], start: float, hz: int) -> dict[str, float]:
    """CPU seconds per role between the first sample at or after `start` and the end.

    A process counts from its first sample inside the window; what it used before is not known.
    """
    first: dict[int, int] = {}
    last: dict[int, ProcSample] = {}
    for s in samples:
        if s.t < start:
            continue
        for pid, p in s.procs.items():
            first.setdefault(pid, p.ticks)
            last[pid] = p
    out: dict[str, float] = {}
    for pid, p in last.items():
        out[p.role] = out.get(p.role, 0.0) + (p.ticks - first[pid]) / hz
    return out


def series(samples: Sequence[Sample], attr: str, role: str | None = None) -> list[int]:
    """`attr` summed over the live processes (of one role) at each sample."""
    return [
        sum(getattr(p, attr) for p in s.procs.values() if role is None or p.role == role)
        for s in samples
    ]
