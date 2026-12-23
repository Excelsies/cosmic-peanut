"""Hyprland placement for tools.footprint (Hyprland 0.5x: configuration and dispatch are Lua).

Hidden is the default: the window goes to the special workspace ``special:cpperf`` and is never
shown. A visible run is opt-in (``--allow-visible --monitor NAME``) and never switches workspaces:
the window goes to the workspace that monitor already shows, which must be **empty** (and have no
special workspace over it), so there is nothing to restore. The run is aborted if a foreign window
appears there, the monitor changes workspace or shows a special workspace, any window of ours is
anywhere else, or has keyboard focus. The window is
started with ``no_initial_focus``/``no_focus`` and never with a ``monitor=`` rule (that one moved
the owner's focus). Nothing here moves, resizes or focuses a window that is not ours. A hidden run
is judged only by what concerns our window (is it still on the special workspace, did it take
focus); the owner changing their own workspaces or focus is not our concern.
"""

import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

HIDDEN_WORKSPACE = "special:cpperf"
DEFAULT_SIZE = (1280, 720)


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


def exec_on_workspace(
    command: str, workspace: str, *, size: tuple[int, int] = DEFAULT_SIZE
) -> None:
    """Start `command` (a shell command line) as a floating window on `workspace`, never focused."""
    if "]==]" in command:
        raise ValueError("command contains the Lua long-bracket terminator")
    rules = (
        f'{{workspace="{workspace} silent", float=true, no_initial_focus=true, no_focus=true, '
        f'size="{size[0]} {size[1]}"}}'
    )
    dispatch(f"hl.dsp.exec_cmd([==[{command}]==], {rules})")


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


@dataclass(frozen=True, slots=True)
class Spot:
    """Where a visible run puts its window."""

    monitor: str
    workspace: str  # the name of the workspace the monitor shows
    target: str  # the same workspace as an exec rule spells it
    size: tuple[int, int]  # logical pixels


def _window_size(spec: str, monitor: dict[str, Any]) -> tuple[int, int]:
    """`full` (the monitor's logical size) or `WxH` no larger than that."""
    width = round(monitor["width"] / monitor["scale"])
    height = round(monitor["height"] / monitor["scale"])
    if monitor["transform"] % 2:  # turned by 90 or 270 degrees
        width, height = height, width
    if spec == "full":
        return width, height
    m = re.fullmatch(r"([1-9]\d*)x([1-9]\d*)", spec)
    if not m or int(m[1]) > width or int(m[2]) > height:
        raise ValueError(f"size {spec!r}: need `full` or WxH up to {width}x{height}")
    return int(m[1]), int(m[2])


def visible_spot(monitor: str, size: str = "1280x720") -> Spot:
    """The empty workspace `monitor` shows now; raises if a visible run must not start there."""
    mons = {m["name"]: m for m in monitors()}
    if monitor not in mons:
        raise ValueError(f"no monitor {monitor!r}; have {sorted(mons)}")
    mon = mons[monitor]
    ws = mon["activeWorkspace"]
    name: str = ws["name"]
    if any(c in name for c in '"\\\n'):
        raise RuntimeError(f"monitor {monitor}: cannot use workspace name {name!r}")
    # only numbered workspaces carry an `id` (Hyprland 0.57)
    target = name if name == str(ws.get("id")) else f"name:{name}"
    spot = Spot(monitor, name, target, _window_size(size, mon))
    problem = spot_problem(spot, lambda _pid: False)
    if problem:
        raise RuntimeError(problem)
    return spot


def spot_problem(spot: Spot, ours: Callable[[int], bool]) -> str | None:
    """Why the visible run may not start or go on at `spot`, or None."""
    mons = {m["name"]: m for m in monitors()}
    where = f"monitor {spot.monitor}"
    if spot.monitor not in mons:
        return f"{where} is gone"
    special = mons[spot.monitor]["specialWorkspace"]["name"]
    if special:
        return f"{where} shows {special!r} on top"
    shown = mons[spot.monitor]["activeWorkspace"]["name"]
    if shown != spot.workspace:
        return f"{where} changed to workspace {shown!r} from {spot.workspace!r}"
    every = clients()
    mine = [c for c in every if ours(c["pid"])]
    foreign = [
        c.get("class", "?")
        for c in every
        if c["workspace"]["name"] == spot.workspace and c not in mine
    ]
    if foreign:
        return f"{where}: workspace {spot.workspace!r} is not empty: {foreign}"
    for c in mine:
        if c["workspace"]["name"] != spot.workspace:
            return f"our window is on workspace {c['workspace']['name']!r}, not {spot.workspace!r}"
    if active_window() in {c["address"] for c in mine}:
        return "our window has keyboard focus"
    return None
