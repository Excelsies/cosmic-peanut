"""Process lifecycle for tools.footprint: one run at a time, clean stops, interrupts that unwind.

The app is started by the compositor (Hyprland's exec), not as our child, so nothing but this
module stops it when the harness fails or is signalled: `RunLock` keeps two harness runs from
overlapping (their shared libraries would change each other's PSS), `interrupts_raise` turns
SIGTERM/SIGHUP into an exception so the caller's `finally` runs, and `stop_tree` kills what the
run started, including children that outlive their root.

"Ours" is decided by identity, never by a command line: a process is ours if it is a pid the run
saw *and* still has the start time recorded then (pid reuse), a descendant of such a root, or
carries the run's marker variable (``FOOTPRINT_RUN_DIR=<run dir>``, inherited only by what the
launch started) in its environment. Someone running ``tail -f <run dir>/app.log`` is not matched.
"""

import contextlib
import os
import signal
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from types import FrameType
from typing import Any

from tools import footprint_proc as fp

try:
    import fcntl
except ImportError:  # not Linux/macOS (the harness only runs on Linux)
    fcntl = None  # type: ignore[assignment]


class LockHeld(RuntimeError):
    pass


class Interrupted(BaseException):
    """The harness was sent SIGTERM or SIGHUP; unwind through the `finally` blocks."""


class RunLock:
    """An exclusive, non-blocking flock for the whole `run`/`batch` command."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh: Any = None

    def __enter__(self) -> "RunLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open(
            "a"
        )  # no truncation: a refused run must not blank the holder's pid
        try:
            fcntl.flock(self._fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._fh.close()
            raise LockHeld(
                f"another footprint run holds {self.path}; wait for it (one instance at a time)"
            ) from None
        self._fh.seek(0)
        self._fh.truncate()
        self._fh.write(str(os.getpid()))
        self._fh.flush()
        return self

    def __exit__(self, *exc: object) -> None:
        fcntl.flock(self._fh, fcntl.LOCK_UN)
        self._fh.close()


@contextlib.contextmanager
def interrupts_raise() -> Iterator[None]:
    def handler(signum: int, _frame: FrameType | None) -> None:
        raise Interrupted(signal.Signals(signum).name)

    old = {s: signal.signal(s, handler) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for s, h in old.items():
            signal.signal(s, h)


def is_alive(pid: int) -> bool:
    try:
        return fp.parse_stat(Path(f"/proc/{pid}/stat").read_text()).state not in ("Z", "X")
    except (OSError, ValueError, IndexError):
        return False


def start_time(pid: int) -> int:
    """Start time (clock ticks since boot) of `pid`; 0 when it is gone."""
    try:
        return fp.parse_stat(Path(f"/proc/{pid}/stat").read_text()).start
    except (OSError, ValueError, IndexError):
        return 0


def pids_with_env(key: str, value: str) -> list[int]:
    """Own-uid processes whose environment holds exactly ``key=value`` (split on NUL).

    An unreadable environ means not ours. This process is excluded."""
    entry = f"{key}={value}".encode()
    uid = os.getuid()
    out: list[int] = []
    for d in Path("/proc").iterdir():
        if not d.name.isdigit() or int(d.name) == os.getpid():
            continue
        try:
            if d.stat().st_uid != uid:
                continue
            if entry in (d / "environ").read_bytes().split(b"\0"):
                out.append(int(d.name))
        except OSError:
            continue
    return sorted(out)


def stop_tree(
    root: int,
    seen: Mapping[int, int],
    ctl: Any,
    waits: Sequence[float] = (20.0, 15.0, 5.0),
    env_marker: tuple[str, str] | None = None,
) -> list[int]:
    """Quit through the app's window, then SIGTERM, then SIGKILL; return the pids still alive.

    `seen` maps each pid the run saw to its start time; a pid whose start time changed is a
    different process and is left alone. The root's descendants count only while the root is
    still the process we saw. Only processes of this run are ever signalled (see module docs).
    """

    def candidates() -> set[int]:
        found = {p for p, st in seen.items() if start_time(p) == st}
        if root in found:
            found |= set(fp.descendants(root))
        if env_marker:
            found |= set(pids_with_env(*env_marker))
        return {p for p in found if is_alive(p)}

    def wait_gone(seconds: float) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if not candidates():
                return True
            time.sleep(0.1)
        return not candidates()

    if ctl is not None:
        with contextlib.suppress(OSError, RuntimeError, ValueError):
            ctl.call(cmd="quit")
    for sig, wait in zip((None, signal.SIGTERM, signal.SIGKILL), waits, strict=False):
        if wait_gone(0.0):
            break
        if sig is not None:
            for p in candidates():
                with contextlib.suppress(OSError):
                    os.kill(p, sig)
        if wait_gone(wait):
            break
    time.sleep(0.2)
    return sorted(candidates())
