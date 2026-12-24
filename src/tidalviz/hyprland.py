"""Hyprland window visibility (Linux): is any window of this process on a monitor?

WebKitGTK never sets `document.visibilityState` to "hidden" on Hyprland (GTK3 has no suspended
state), so a window on a workspace no monitor shows keeps drawing every frame. The host asks
this module instead and tells the shell (`windowVisibility`, docs/protocols.md §4). Every
doubt reads as visible: a wrong "hidden" would freeze a visualizer the user is watching.

The same replies give the window's monitor's true scale (`window_scale`), which GTK 3 cannot:
the shell caps the canvas size at it (docs/protocols.md §4 `display`). Unknown reads as 0.
"""

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

log = logging.getLogger(__name__)

# socket2 events after which our window may have appeared on or left a monitor. Deliberately
# not activewindow/windowtitle (several per second while a terminal title animates), fullscreen
# or changefloatingmode (they don't move a window between workspaces). Only `screencast` is
# counted: 0.56.2 posts `screencastv2` alongside every one (ScreenshareSession.cpp), so counting
# both would count each cast twice.
EVENTS = frozenset(
    {
        "workspace", "workspacev2", "focusedmon", "focusedmonv2", "activespecial",
        "activespecialv2", "moveworkspace", "moveworkspacev2", "movewindow", "movewindowv2",
        "openwindow", "closewindow", "pin", "monitoradded", "monitoraddedv2", "monitorremoved",
        "monitorremovedv2", "screencast", "configreloaded",  # the last: a monitor's scale may change
    }
)  # fmt: skip
DEBOUNCE_S = 0.075  # looks at least this far apart: a workspace switch emits 2-6 events at once
BACKOFF_S = (0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0)  # reconnect delays; the last one repeats
STABLE_S = 5.0  # an event connection up this long was healthy: backoff and warning start over
TIMEOUT_S = 2.0  # one request (connect, send, read to EOF)
MAX_REPLY = 4 * 1024 * 1024
MAX_LINE = 1024 * 1024
MAX_SCALE = 16  # anything above is not a monitor scale


def window_visible(clients: Any, monitors: Any, pid: int, *, screencast: bool = False) -> bool:
    """Whether a window of ``pid`` is on screen, from `j/clients` and `j/monitors` replies.

    Visible: mapped, and pinned or on a workspace some monitor shows (its active workspace, or
    its open special workspace). Fullscreen state, occlusion and group tabs (`hidden`) are not
    considered. Visible regardless: a screencast is running, our window isn't listed (not
    mapped yet), or a reply has an unexpected shape.
    """
    if screencast or not isinstance(clients, list) or not isinstance(monitors, list):
        return True
    shown = _shown(cast(list[Any], monitors))
    if not shown:
        return True
    ours = _ours(cast(list[Any], clients), pid)
    return not ours or any(_on_screen(c, shown) for c in ours)


def window_scale(clients: Any, monitors: Any, pid: int, *, hidden_too: bool = False) -> float:
    """The true scale (1.5, say, where GTK 3 reports 2) of the monitor showing a window of
    ``pid``; 0 when unknown. The largest, with windows on several.

    A hidden window has none: Hyprland parks it on whichever monitor has focus. ``hidden_too``
    takes that one anyway, for a window that was never on screen.
    """
    if not isinstance(clients, list) or not isinstance(monitors, list):
        return 0.0
    ours = _ours(cast(list[Any], clients), pid)
    if not hidden_too:
        shown = _shown(cast(list[Any], monitors))
        ours = [c for c in ours if _on_screen(c, shown)]
    ids = [c.get("monitor") for c in ours]
    return max(
        (_scale(m.get("scale")) for m in _dicts(cast(list[Any], monitors)) if m.get("id") in ids),
        default=0.0,
    )


def _scale(value: Any) -> float:
    """A monitor's scale from the reply, or 0. Hyprland prints two decimals (1.33); Wayland's
    fractional scales are 120ths, so the nearest one is the real scale (4/3)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return round(value * 120) / 120 if 0 < value <= MAX_SCALE else 0.0


def unreadable_reply(clients: list[Any], monitors: list[Any], pid: int) -> str | None:
    """Why `window_visible` had to assume "visible" for want of a workspace it can name (a
    Hyprland version that spells workspaces another way), or None."""
    if monitors and not _shown(monitors):
        return "no monitor reply names a workspace"
    for c in _ours(clients, pid):
        on_a_workspace = c.get("mapped") is not False and c.get("pinned") is not True
        if on_a_workspace and _workspace_key(c.get("workspace")) is None:
            return f"our window's workspace can't be read: {c.get('workspace')!r}"
    return None


def _dicts(items: list[Any]) -> list[dict[str, Any]]:
    return [cast(dict[str, Any], x) for x in items if isinstance(x, dict)]


def _ours(clients: list[Any], pid: int) -> list[dict[str, Any]]:
    return [c for c in _dicts(clients) if c.get("pid") == pid]


def _shown(monitors: list[Any]) -> set[str | int]:
    """The workspaces some monitor shows: its active one and its open special one."""
    keys = (
        _workspace_key(m.get(key))
        for m in _dicts(monitors)
        for key in ("activeWorkspace", "specialWorkspace")
    )
    return {k for k in keys if k is not None}


def _workspace_key(ws: Any) -> str | int | None:
    """What names a workspace in both replies, or None for none (or an unknown shape).

    0.57 gives every workspace an `address` ("" when no special one is open) and only numbered
    ones an `id`; 0.56 has no `address`, and `id` 0 when no special workspace is open."""
    if not isinstance(ws, dict):
        return None
    d = cast(dict[str, Any], ws)
    if "address" in d:
        address = d["address"]
        return address if isinstance(address, str) and address else None
    ws_id = d.get("id")
    if isinstance(ws_id, int) and not isinstance(ws_id, bool) and ws_id != 0:
        return ws_id
    return None


def _on_screen(c: dict[str, Any], shown: set[str | int]) -> bool:
    if c.get("mapped") is False:
        return False
    if c.get("pinned") is True:
        return True
    key = _workspace_key(c.get("workspace"))
    return key is None or key in shown


class HyprlandWatcher:
    """Follows Hyprland's event socket and calls ``on_change(visible)`` when our window goes
    on or off screen (starting from visible). Lives on the asyncio loop: `start`, then `stop`.

    After a relevant event it asks `.socket.sock` for `j/clients` and `j/monitors` and applies
    `window_visible`: at once for the first event after a quiet spell (no stale frame on a switch
    in), then once more for the rest of its burst, so looks are at least ``debounce`` apart. When Hyprland can't be reached, or answers unexpectedly, it
    reads as visible, logs once, and reconnects with ``backoff``.
    """

    def __init__(
        self,
        socket_dir: Path,
        pid: int,
        on_change: Callable[[bool], None],
        *,
        debounce: float = DEBOUNCE_S,
        backoff: Sequence[float] = BACKOFF_S,
        timeout: float = TIMEOUT_S,
        stable_after: float = STABLE_S,
        on_look: Callable[[], None] | None = None,
    ) -> None:
        self.socket_dir = socket_dir
        self._pid = pid
        self._on_change = on_change
        self._on_look = on_look
        self._debounce = debounce
        self._backoff = tuple(backoff)
        self._timeout = timeout
        self._stable_after = stable_after
        self._visible = True
        self._scale = 0.0
        self._screencasts = 0
        self._connected_at: float | None = None  # loop time the event socket connected
        self._warned = False
        self._task: asyncio.Task[None] | None = None

    @property
    def visible(self) -> bool:
        return self._visible

    @property
    def scale(self) -> float:
        """The true scale of the monitor our window was last seen on (0 = unknown)."""
        return self._scale

    async def read_scale(self) -> float:
        """Ask Hyprland now; on failure the last known scale stays."""
        try:
            self._take_scale(await self._request("j/clients"), await self._request("j/monitors"))
        except Exception as e:  # as in `_look`
            log.debug("Hyprland scale request failed (%r)", e)
        return self._scale

    async def confirm_hidden(self) -> bool:
        """Ask again, for something that must not happen to a window in use: True only when
        the events that would show it again are being heard and a fresh reply says hidden."""
        if self._connected_at is None:
            return False
        try:
            clients = await self._request("j/clients")
            monitors = await self._request("j/monitors")
            if unreadable_reply(clients, monitors, self._pid):
                return False
            return not window_visible(
                clients, monitors, self._pid, screencast=self._screencasts > 0
            )
        except Exception as e:  # as in `_look`
            log.debug("Hyprland request failed (%r); treating the window as visible", e)
            return False

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _run(self) -> None:
        failures = 0
        while True:  # ends when stop() cancels the task
            self._connected_at = None
            try:
                await self._watch()
                problem = "Hyprland event socket closed"
            except (OSError, ValueError) as e:
                problem = f"Hyprland event socket unavailable ({e})"
            except Exception:  # never let a bug leave the window marked hidden
                log.exception("Hyprland watcher failed")
                problem = "Hyprland watcher failed"
            # A socket that accepts and drops at once is still failing: keep backing off.
            stable = self._stable()
            self._screencasts = 0
            self._set(True)
            if stable:
                self._warned = False  # news after a healthy run
            self._report(problem)
            failures = 0 if stable else failures + 1
            await asyncio.sleep(self._backoff[min(failures, len(self._backoff) - 1)])

    async def _watch(self) -> None:
        """Read events until the socket closes, looking on connect and after relevant ones."""
        reader, writer = await asyncio.open_unix_connection(
            self.socket_dir / ".socket2.sock", limit=MAX_LINE
        )
        try:
            loop = asyncio.get_running_loop()
            self._connected_at = loop.time()
            due: float | None = loop.time()  # when the pending look runs; the first: now
            looked = due  # when the last look started
            while True:
                if due is not None and due <= loop.time():
                    due = None
                    looked = loop.time()
                    await self._look()
                try:
                    wait = None if due is None else max(0.0, due - loop.time())
                    line = await asyncio.wait_for(reader.readline(), wait)
                except TimeoutError:  # the pending look is due
                    continue
                except ValueError:  # a line over MAX_LINE: skipped
                    continue
                if not line:
                    return
                if self._relevant(line) and due is None:
                    due = looked + self._debounce  # in the past after a quiet spell: at once
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    def _relevant(self, line: bytes) -> bool:
        name, sep, data = line.decode("utf-8", "replace").rstrip("\n").partition(">>")
        if not sep or name not in EVENTS:
            return False
        if name == "screencast":  # "STATE,OWNER"; several casts can overlap
            state = data.partition(",")[0]
            if state == "1":
                self._screencasts += 1
            elif state == "0":
                self._screencasts = max(0, self._screencasts - 1)
        return True

    async def _look(self) -> None:
        try:
            clients = await self._request("j/clients")
            monitors = await self._request("j/monitors")
            visible = window_visible(clients, monitors, self._pid, screencast=self._screencasts > 0)
            problem = unreadable_reply(clients, monitors, self._pid)
        except Exception as e:  # unreachable, slow, or a reply that breaks json (RecursionError)
            self._report(f"Hyprland request failed ({e!r})")
            self._set(True)
            return
        self._take_scale(clients, monitors)  # before `_set`: known when the window is shown
        if problem:  # not a healthy look: `_warned` stays, so this is said once
            self._report(problem)
            self._set(True)
            return
        if self._stable():
            self._warned = False
        self._set(visible)
        if self._on_look is not None:  # our window may have moved without changing visibility
            try:
                self._on_look()
            except Exception:
                log.exception("Hyprland look callback failed")

    def _take_scale(self, clients: list[Any], monitors: list[Any]) -> None:
        scale = window_scale(clients, monitors, self._pid)
        if not scale and not self._scale:  # never on screen yet: where it is parked will do
            scale = window_scale(clients, monitors, self._pid, hidden_too=True)
        self._scale = scale or self._scale

    async def _request(self, command: str) -> list[Any]:
        """One request on `.socket.sock` (Hyprland answers, then closes). JSON list or raises."""
        async with asyncio.timeout(self._timeout):
            reader, writer = await asyncio.open_unix_connection(self.socket_dir / ".socket.sock")
            try:
                writer.write(command.encode())
                await writer.drain()
                reply = bytearray()
                while chunk := await reader.read(65536):  # bounded by MAX_REPLY and the timeout
                    reply += chunk
                    if len(reply) > MAX_REPLY:
                        raise ValueError(f"{command}: reply over {MAX_REPLY} bytes")
            finally:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
        data = json.loads(reply)
        if not isinstance(data, list):
            raise ValueError(f"{command}: unexpected reply")
        return cast(list[Any], data)

    def _stable(self) -> bool:
        since = self._connected_at
        return since is not None and asyncio.get_running_loop().time() - since >= self._stable_after

    def _set(self, visible: bool) -> None:
        if visible == self._visible:
            return
        self._visible = visible
        log.info("window %s", "on screen" if visible else "on a hidden workspace")
        try:
            self._on_change(visible)
        except Exception:
            log.exception("Hyprland visibility callback failed")

    def _report(self, problem: str) -> None:
        """Warn once per run of failures (until the event socket has stayed up `stable_after`
        and a look succeeds, or it drops after that); then debug."""
        if self._warned:
            log.debug("%s", problem)
            return
        self._warned = True
        log.warning("%s; treating the window as visible", problem)


def watcher_from_env(
    pid: int,
    on_change: Callable[[bool], None],
    env: Mapping[str, str] = os.environ,
    *,
    on_look: Callable[[], None] | None = None,
) -> HyprlandWatcher | None:
    """A watcher for the Hyprland session in ``env``, or None outside Hyprland or when
    ``TIDALVIZ_HYPRLAND_VISIBILITY=0`` opts out."""
    signature = env.get("HYPRLAND_INSTANCE_SIGNATURE")
    if not signature or env.get("TIDALVIZ_HYPRLAND_VISIBILITY") == "0":
        return None
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return HyprlandWatcher(Path(runtime) / "hypr" / signature, pid, on_change, on_look=on_look)
