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
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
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


@contextlib.contextmanager
def interrupts_deferred() -> Iterator[list[str]]:
    """Note SIGINT, SIGTERM and SIGHUP instead of raising, so a cleanup is never cut short; the
    caller raises for the names listed."""
    got: list[str] = []

    def handler(signum: int, _frame: FrameType | None) -> None:
        got.append(signal.Signals(signum).name)

    old = {s: signal.signal(s, handler) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        yield got
    finally:
        for s, h in old.items():
            signal.signal(s, h)


EXIT_ORPHANED = 75


def watch_harness(
    pid: int,
    start: int,
    max_seconds: float,
    close: Callable[[], object],
    *,
    interval: float = 1.0,
    grace: float = 5.0,
) -> threading.Thread:
    """Run inside the app: exit once the harness (`pid` started at `start`) is gone, or after
    `max_seconds`. The compositor is the app's parent, so nothing else would end it, and its window
    never takes keyboard focus. Works from its own thread while the GTK loop is stuck: `close` is
    given `grace` seconds, then the processes below us are killed and we `os._exit`."""

    def watch() -> None:
        deadline = time.monotonic() + max_seconds
        while start_time(pid) == start and is_alive(pid) and time.monotonic() < deadline:
            time.sleep(interval)
        print("footprint: the harness is gone or the run is over time; exiting", file=sys.stderr)
        threading.Thread(target=close, daemon=True).start()
        time.sleep(grace)
        for child in set(fp.descendants(os.getpid())) - {os.getpid()}:
            with contextlib.suppress(OSError):
                os.kill(child, signal.SIGKILL)
        sys.stderr.flush()
        os._exit(EXIT_ORPHANED)

    thread = threading.Thread(target=watch, name="footprint-watch", daemon=True)
    thread.start()
    return thread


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


def has_env(pid: int, key: str, value: str) -> bool:
    """Whether `pid` is a process of our uid whose environment holds exactly ``key=value``
    (split on NUL). A process we cannot read is not ours."""
    d = Path(f"/proc/{pid}")
    try:
        return d.stat().st_uid == os.getuid() and f"{key}={value}".encode() in (
            d / "environ"
        ).read_bytes().split(b"\0")
    except OSError:
        return False


def pids_with_env(key: str, value: str) -> list[int]:
    """The processes that `has_env`; this process is excluded."""
    pids = (int(d.name) for d in Path("/proc").iterdir() if d.name.isdigit())
    return sorted(p for p in pids if p != os.getpid() and has_env(p, key, value))


def stop_tree(
    root: int,
    seen: Mapping[int, int],
    ctl: Any,
    waits: Sequence[float] = (20.0, 15.0, 5.0),
    env_marker: tuple[str, str] | None = None,
    appear_within: float = 0.0,
) -> list[int]:
    """Quit through the app's window, then SIGTERM, then SIGKILL; return the pids still alive.
    An app that cannot be asked (no control socket, or `quit` fails) is signalled at once.
    `appear_within` is for a launch that was aborted: the app may not exist yet, so for that long
    every marked process that shows up is sent SIGTERM.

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

    def send(sig: int, pids: set[int]) -> None:
        for p in pids:
            with contextlib.suppress(OSError):
                os.kill(p, sig)

    asked = False
    if ctl is not None:
        with contextlib.suppress(OSError, RuntimeError, ValueError):
            ctl.call(cmd="quit")
            asked = True
    signalled: set[int] = set()
    end = time.monotonic() + (0.0 if asked else appear_within)
    while time.monotonic() < end:
        new = candidates() - signalled
        send(signal.SIGTERM, new)
        signalled |= new
        time.sleep(0.1)
    for sig, wait in zip((None, signal.SIGTERM, signal.SIGKILL), waits, strict=False):
        if wait_gone(0.0):
            break
        if sig is None and not asked:
            continue  # nothing to wait for: no one was asked to quit
        if sig is not None:
            send(sig, candidates() - (signalled if sig == signal.SIGTERM else set()))
        if wait_gone(wait):
            break
    time.sleep(0.2)
    return sorted(candidates())
