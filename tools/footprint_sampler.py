"""One sampling tick over a process tree, and what makes a run fail.

A run fails (rather than averaging in zeros) when the host exits, when a web or network
process of the tree exits mid-run, or when too many samples had to be skipped because a core
process could not be read. A skipped sample is not recorded at all: a half-read tree would
dip the total.
"""

from pathlib import Path

from tools import footprint_proc as fp

CORE_ROLES = ("host", "web", "network", "gpu")


class RunFailed(RuntimeError):
    pass


class TreeSampler:
    def __init__(self, root: int, proc: Path = fp.PROC, max_skip_fraction: float = 0.05) -> None:
        self.root = root
        self.proc = proc
        self.max_skip_fraction = max_skip_fraction
        self.samples: list[fp.Sample] = []
        self.seen: dict[int, int] = {}  # pid -> start time, for pid-reuse-safe stopping
        self.core: dict[int, str] = {}  # pid -> role, for the core processes seen so far
        self.ticks = 0
        self.skipped = 0
        self.tree: list[int] = []

    def _start(self, pid: int) -> int:
        try:
            return fp.parse_stat((self.proc / str(pid) / "stat").read_text()).start
        except (OSError, ValueError, IndexError):
            return 0

    def _role_by_comm(self, pid: int) -> str:
        try:
            st = fp.parse_stat((self.proc / str(pid) / "stat").read_text())
        except (OSError, ValueError, IndexError):
            return "other"
        return fp.role_of(st.comm, is_root=pid == self.root)

    def tick(self, now: float) -> None:
        tree = fp.descendants(self.root, self.proc)
        if not tree:
            raise RunFailed("host process exited")
        self.tree = tree
        for pid in tree:
            if pid not in self.seen:
                self.seen[pid] = self._start(pid)
        for pid, role in self.core.items():
            if pid not in tree:
                raise RunFailed(f"{role} process {pid} exited during the run")
        procs: dict[int, fp.ProcSample] = {}
        unreadable_core = False
        for pid in tree:
            s = fp.read_proc(pid, self.root, self.proc)
            if s is None:
                unreadable_core |= pid in self.core or self._role_by_comm(pid) in CORE_ROLES
                continue
            procs[pid] = s
            if s.role in CORE_ROLES:
                self.core[pid] = s.role
        self.ticks += 1
        if unreadable_core:
            self.skipped += 1
            if self.skipped > self.max_skip_fraction * self.ticks and self.ticks >= 10:
                raise RunFailed(
                    f"{self.skipped} of {self.ticks} samples could not be read (limit "
                    f"{self.max_skip_fraction:.0%})"
                )
            return
        self.samples.append(fp.Sample(now, procs))
