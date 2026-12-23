"""Hyprland placement for tools.footprint (Hyprland 0.5x: configuration and dispatch are Lua).

Hidden is the default: the window goes to the special workspace ``special:cpperf`` and is never
shown. A visible run is opt-in (``--allow-visible --monitor NAME``) and uses a workspace of our own,
``tidalviz-perf``, which must be empty of other windows before we start; the monitor's previous
workspace is put back on every exit path, but only if the monitor still shows ours (the owner may
have moved on). Nothing here moves, resizes or focuses a window that is not ours. A hidden run is
judged only by what concerns our window (is it still on the special workspace, did it take focus);
the owner changing their own workspaces or focus is not our concern.

Untested on this machine: the dispatch of `set_workspace` with a *named* workspace (the numeric form
was exercised once); the first visible run must be a supervised smoke test.
"""

import json
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any

OWN_NAME = "tidalviz-perf"
OWN_WORKSPACE = f"name:{OWN_NAME}"
HIDDEN_WORKSPACE = "special:cpperf"


def _hyprctl(*args: str) -> str:
    return subprocess.run(
        ["hyprctl", *args], check=True, capture_output=True, text=True, timeout=10
    ).stdout


def dispatch(lua: str) -> None:
    out = _hyprctl("dispatch", lua).strip()
    if out != "ok":
        raise RuntimeError(f"hyprctl dispatch {lua!r}: {out}")


def monitors() -> list[dict[str, Any]]:
    return json.loads(_hyprctl("monitors", "-j"))


def clients() -> list[dict[str, Any]]:
    return json.loads(_hyprctl("clients", "-j"))


def active_window() -> str:
    return json.loads(_hyprctl("activewindow", "-j")).get("address", "")


def exec_on_workspace(command: str, workspace: str, *, size: tuple[int, int] = (1280, 720)) -> None:
    """Start `command` (a shell command line) as a floating window on `workspace`, unfocused."""
    if "]==]" in command:
        raise ValueError("command contains the Lua long-bracket terminator")
    rules = f'{{workspace="{workspace} silent", float=true, size="{size[0]} {size[1]}"}}'
    dispatch(f"hl.dsp.exec_cmd([==[{command}]==], {rules})")


def show_workspace(monitor: str, workspace: str) -> None:
    """Make `monitor` display `workspace`, without focusing the monitor or any window."""
    dispatch(
        f'function() hl.get_monitor("{monitor}"):set_workspace({{workspace="{workspace}"}}) end'
    )


@dataclass(frozen=True, slots=True)
class MonitorInfo:
    name: str
    width: int
    height: int
    refresh_hz: float
    scale: float
    workspace: str


def monitor_of_pid(pid: int) -> MonitorInfo | None:
    """The monitor of the window owned by `pid` (None if it has no window)."""
    for c in clients():
        if c.get("pid") == pid:
            for m in monitors():
                if m["id"] == c["monitor"]:
                    return MonitorInfo(
                        m["name"],
                        m["width"],
                        m["height"],
                        round(m["refreshRate"], 3),
                        m["scale"],
                        c["workspace"]["name"],
                    )
    return None


def placement_problem(pid: int, expected_workspace: str) -> str | None:
    """What is wrong with our window's placement, or None. Only our window is judged."""
    mine = [c for c in clients() if c.get("pid") == pid]
    if not mine:
        return None  # not mapped yet (or already gone): nothing to judge
    if any(c["workspace"]["name"] != expected_workspace for c in mine):
        return f"our window is on workspace {mine[0]['workspace']['name']!r}, not {expected_workspace!r}"
    if active_window() in {c["address"] for c in mine}:
        return "our window has keyboard focus"
    return None


class Visible:
    """Context manager for a visible run on `monitor` (see the module docstring)."""

    def __init__(self, monitor: str) -> None:
        self.monitor = monitor
        self.previous: str | None = None
        self.focused_before: list[str] = []
        self.window_before = ""

    def __enter__(self) -> "Visible":
        mons = {m["name"]: m for m in monitors()}
        if self.monitor not in mons:
            raise ValueError(f"no monitor {self.monitor!r}; have {sorted(mons)}")
        foreign = [c for c in clients() if c["workspace"]["name"] == OWN_NAME]
        if foreign:
            raise RuntimeError(
                f"workspace {OWN_NAME!r} already holds {len(foreign)} window(s) that are not ours; "
                "refusing to show it"
            )
        self.previous = mons[self.monitor]["activeWorkspace"]["name"]
        self.focused_before = [n for n, m in mons.items() if m["focused"]]
        self.window_before = active_window()
        show_workspace(self.monitor, OWN_WORKSPACE)
        time.sleep(0.3)
        return self

    def __exit__(self, *exc: object) -> None:
        if self.previous is None:
            return
        try:
            mons = {m["name"]: m for m in monitors()}
            if self.monitor not in mons:
                print(
                    f"footprint: monitor {self.monitor!r} is gone; nothing to restore",
                    file=sys.stderr,
                )
                return
            if mons[self.monitor]["activeWorkspace"]["name"] == OWN_NAME:
                show_workspace(self.monitor, self.previous)
        except (
            OSError,
            RuntimeError,
            subprocess.SubprocessError,
        ) as e:  # never mask the real error
            print(f"footprint: could not restore {self.monitor!r}: {e}", file=sys.stderr)

    def focus_problem(self, our_pids: set[int]) -> str | None:
        """Non-None when focus is on one of our windows (we must never take it)."""
        mine = {c["address"] for c in clients() if c.get("pid") in our_pids}
        if active_window() in mine:
            return "our window has keyboard focus"
        return None
