"""The host core: wires settings, registry, servers, audio pipeline and dev watcher.

GUI-free so it can be tested with a real WebSocket client; the window is injected as a
`WindowControl` (tidalviz.window implements it with pywebview).
"""

import asyncio
import contextlib
import enum
import logging
import os
import struct
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable, Coroutine, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import numpy as np
import psutil

from tidalviz.bench import BenchRecorder
from tidalviz.capture import (
    AudioApp,
    AudioSource,
    SyntheticSource,
    app_source,
    list_audio_apps,
    load_player,
    player_available,
    player_source,
    system_source,
)
from tidalviz.media import MediaBridge
from tidalviz.pipeline import AudioPipeline
from tidalviz.plugins import DevFolderWatcher, ManifestError, PluginRegistry
from tidalviz.plugins.git import GitFetcher
from tidalviz.plugins.registry import PendingInstall
from tidalviz.server.runner import DEFAULT_WEB_DIR, HostServers
from tidalviz.settings import Settings
from tidalviz.transport.control import HANG_AFTER_S, TextSocket
from tidalviz.unload import HiddenUnload, WebProcess

if TYPE_CHECKING:
    from tidalviz.hyprland import HyprlandWatcher

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
CLICK_INTERVAL_S = 2.0
# Between clicks for new plugin iframes: under any two switches, over a burst of requests.
EARLY_CLICK_INTERVAL_S = 0.1
MAX_NOTICES = 20  # statuses kept for a shell that has not connected yet
RECOVER_INTERVAL_S = 60.0  # how long a hang reload counts against what was showing
RESTARTED_TEXT = "The visualizer stopped responding, so Tidalviz restarted it."
STATS_INTERVAL_S = 1.0
SCALE_WAIT_S = 0.25  # `hello` and the stats tick never wait longer for Hyprland's scale
MONITOR_READS_S = (0.0, 0.05, 0.15, 0.4)  # after a show or a move: the pause before each
# System Settings → Privacy & Security → Screen & System Audio Recording (process taps).
# Linux has no such permission (PipeWire capture is unrestricted), so there is nothing to open.
PERMISSIONS_URL: str | None = (
    "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
    if sys.platform == "darwin"
    else None
)
# Settings the shell owns; anything else in a `settings` message is ignored.
SHELL_SETTINGS = (
    "quality",
    "reduceFlashing",
    "autoCycleSeconds",
    "unloadHiddenSeconds",
    "hudVisible",
    "photosensitivityNoticeSeen",
    "transparent",
    "backgroundOpacity",
    "visualOpacity",
)


class WindowControl(Protocol):
    def fullscreen(self) -> None: ...
    def float_on_top(self) -> None: ...
    def borderless(self) -> None: ...
    def quit(self) -> None: ...
    def click_plugin(self) -> None: ...
    def recover_webview(self) -> None: ...
    def pick_folder(self, directory: str | None = None) -> str | None: ...
    def pick_audio_files(self, directory: str | None, extensions: Sequence[str]) -> list[str]: ...
    def refresh_hz(self) -> float: ...  # the window's monitor, 0 = unknown


def open_url(url: str) -> None:
    subprocess.run(["/usr/bin/open", url], check=False)


def make_source(
    source_id: str, apps: Sequence[AudioApp] | None = None, *, root: Path | None = None
) -> AudioSource:
    """`system`, `app:<pid>`, `synthetic:<kind>` or `player` → a source. ``apps`` reuses a
    listing; ``root`` (the data dir) is where the player keeps its queue."""
    if source_id == "player":
        if root is None or not player_available():
            raise ValueError("the file player is not available here")
        return player_source(root)
    if source_id == "system":
        return system_source()
    if source_id.startswith("app:"):
        pid = int(source_id.removeprefix("app:"))
        app = next((a for a in (list_audio_apps() if apps is None else apps) if a.pid == pid), None)
        if app is None:
            raise ValueError(f"app {pid} is not playing audio")
        return app_source(app)
    if source_id.startswith("synthetic:"):
        return SyntheticSource(source_id.removeprefix("synthetic:"))
    raise ValueError(f"unknown source {source_id!r}")


def audio_apps() -> list[AudioApp]:
    """Blocking (pw-dump, or a Core Audio query): run it off the event loop."""
    try:
        return list_audio_apps()
    except Exception:
        log.exception("listing audio apps failed")
        return []


PLAYER_NO_START = "The file player could not start: GStreamer would not load"


class SourceSwitch(enum.Enum):
    SWITCHED = "switched"
    NO_ENGINE = "no-engine"  # the player's GStreamer engine would not load
    REFUSED = "refused"  # the source could not be made
    SUPERSEDED = "superseded"  # a newer choice or the shutdown took over: not an error


class Host:
    def __init__(
        self,
        *,
        root: Path,
        builtin_dirs: Sequence[Path],
        window: WindowControl,
        source_id: str | None = None,
        web_dir: Path = DEFAULT_WEB_DIR,
        dev: bool = False,
        hang_after: float = HANG_AFTER_S,
        fetcher: GitFetcher | None = None,
        open_url: Callable[[str], None] = open_url,
        bench_key: str | None = None,
        watch_hyprland: bool = False,
        web_process: WebProcess | None = None,
        clock: Callable[[], float] = time.monotonic,  # for the heartbeat watchdog and recovery
    ) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.settings = Settings(root / "settings.json")
        # The source of this launch: `--source`, files on the command line, or the saved choice.
        # Kept out of `settings.data`, which any later settings change saves in full.
        self._active_source: str = (
            source_id if source_id is not None else self.settings.data["source"]
        )
        self._launch_override = source_id is not None  # --source or files: never saved
        self._closing = False
        self.registry = PluginRegistry(root, builtin_dirs, fetcher=fetcher)
        self.bench = BenchRecorder(bench_key) if bench_key is not None else None
        if bench_key is not None:
            self.settings.data["active"] = bench_key  # this launch only; not persisted
        self.window = window
        self._root = root
        self.media = MediaBridge(self._send_media, window)
        self._open_url = open_url
        self.dev = dev
        self.servers = HostServers(
            self.registry,
            web_dir=web_dir,
            dev=dev,
            on_message=self._on_message,
            on_client_count=self._on_client_count,
            on_connect=self._on_connect,
            on_hang=self._on_hang,
            hang_after=hang_after,
            clock=clock,
        )
        self._loop: asyncio.AbstractEventLoop | None = None
        self._last_click = -CLICK_INTERVAL_S
        self._last_early_click = -EARLY_CLICK_INTERVAL_S
        self._clock = clock
        # Visualizer showing at a hang (None: nothing that can be disabled) -> the time of its
        # last hang reload. Only the last `RECOVER_INTERVAL_S` are kept.
        self._hang_reloads: dict[str | None, float] = {}
        self._throttled: bool | None = None
        self._refresh_hz = 0.0
        self._scale = 0.0  # the window's monitor's true scale (Hyprland), 0 = unknown
        self._tasks: set[asyncio.Future[Any]] = set()
        self._monitor_reads_left = 0
        self._monitor_task: asyncio.Future[Any] | None = None
        self._notices: list[dict[str, Any]] = []  # sent to the next shell after its hello
        self._source_request = 0  # the latest setSource wins, whichever listing finishes first
        # Onset frames published (index, host time) — appended on the analysis thread; deque
        # appends are atomic. Latency = when the shell reports seeing one, minus its time.
        self._onsets: deque[tuple[int, float]] = deque(maxlen=64)
        self._latency_ms: deque[float] = deque(maxlen=256)
        self._process = psutil.Process()
        self._stats_task: asyncio.Task[None] | None = None
        self.watcher = DevFolderWatcher(
            self._dev_changed,
            revalidate=self.registry.reload,
            on_manifest_errors=self._dev_manifest_errors,
        )
        self.pipeline: AudioPipeline | None = None
        # Whether the window is on screen (Linux/Hyprland: `hyprland.py`; elsewhere always).
        # Read by the analysis thread; frames aren't published while it is False.
        self._window_visible = True
        self._watch_hyprland = watch_hyprland
        self._hyprland: HyprlandWatcher | None = None  # imported on Linux only
        self._minimized = False  # as GTK reports it; no frames are held back for it
        self._fetching = 0  # installs and updates not yet at their trust prompt
        self._install_prompt: str | None = None  # the prompt the shell is showing
        # Where the host can end the web process of a hidden window, it does the unloading.
        self._unload: HiddenUnload | None = None
        if web_process is not None:
            self._unload = HiddenUnload(
                web_process,
                seconds=lambda: self.settings.data["unloadHiddenSeconds"],
                blocked=self._must_keep_the_page,
                confirm_hidden=self._still_hidden,
                before_end=self.servers.control.release,
            )

    # --- lifecycle ------------------------------------------------------------------------

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.settings.enable_background_writes()  # no fsync on the loop; `stop` flushes
        await self.servers.start()
        if self._active_source == "player" and player_available():
            with contextlib.suppress(ValueError):  # `_initial_source` falls back with a notice
                await asyncio.to_thread(load_player)  # imports GStreamer, off the loop
        self.pipeline = AudioPipeline(self._initial_source(), self._publish)
        self.media.bind(self.pipeline.source)
        self.pipeline.pause()  # resumed when a shell connects
        self.pipeline.start()
        for key, folder in self.registry.dev_folders().items():
            self.watcher.add(key, folder)
        self.watcher.start()
        self._process.cpu_percent(None)  # prime: the first call always returns 0
        self._stats_task = asyncio.create_task(self._stats_loop())
        if sys.platform == "linux" and self._watch_hyprland:
            from tidalviz.hyprland import watcher_from_env

            self._hyprland = watcher_from_env(
                os.getpid(),
                self.set_window_visible,
                on_look=self._read_monitor_soon,  # it may have moved
            )
            if self._hyprland is not None:
                self._hyprland.start()

    def _initial_source(self) -> AudioSource:
        """The saved source, or system audio if it is gone (an app:<pid> whose app quit)."""
        source_id = self._active_source
        try:
            return make_source(source_id, root=self._root)
        except ValueError as e:
            # A saved `app:<pid>` is usually gone after a restart; don't refuse to launch.
            log.warning("saved source unavailable (%s); using system audio", e)
        self._active_source = "system"
        if not self._launch_override:  # the saved choice is stale: heal it, so the notice is once
            self.settings.update({"source": "system"})
        self._notices.append(
            {
                "type": "status",
                "level": "warn",
                "text": f"Audio source {source_id} is no longer available; capturing all audio.",
            }
        )
        return make_source("system")

    async def stop(self) -> None:
        self._closing = True  # nothing may create a source on a pipeline that is stopping
        try:
            await self._stop_parts()
        finally:
            await asyncio.to_thread(self.settings.close)  # flush even if a step above raised

    async def _stop_parts(self) -> None:
        if self._unload is not None:
            self._unload.close()
        if self._hyprland is not None:
            await self._hyprland.stop()
        if self._stats_task is not None:
            self._stats_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._stats_task
        await asyncio.to_thread(self.watcher.stop)
        self.media.bind(None)
        if self.pipeline is not None:
            await asyncio.to_thread(self.pipeline.stop)
        await self.servers.stop()

    def _publish(self, data: bytes) -> None:
        """Analysis thread → event loop; the hub keeps only the newest frame. Nothing goes out
        while the window is off screen (analysis keeps running, so tempo and gain stay current)."""
        if not self._window_visible:
            return
        if data[6] & 1:  # onset flag (protocols §1)
            self._record_onset(data)
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._deliver, data)

    def _deliver(self, data: bytes) -> None:
        if not self._window_visible:  # hidden after this frame was handed over
            return
        if self.servers.hub.publish(data):  # carried a dropped frame's onset onto this one
            self._record_onset(data)

    def _record_onset(self, data: bytes) -> None:
        (index,) = struct.unpack_from("<I", data, 8)
        (host_time,) = struct.unpack_from("<d", data, 16)
        self._onsets.append((index, host_time))

    def use_dev_folder(self, folder: Path) -> str:
        """Register a plugin folder in place and make its first visualizer active."""
        repo = self.registry.add_dev_folder(folder)
        key = next(v["key"] for v in self.registry.visualizers() if v["repo"] == repo)
        self.settings.update({"active": key})
        return key

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Future[Any]:
        """Run a coroutine on the loop, keeping a reference until it finishes."""
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _broadcast_threadsafe(self, msg: dict[str, Any]) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(lambda: self._spawn(self.servers.control.broadcast_json(msg)))

    def _dev_changed(self, repo: str, paths: list[Path]) -> None:
        """Watcher thread: a dev folder changed → hot-reload its visualizers."""
        for v in self.registry.visualizers():
            if v["repo"] == repo:
                self._broadcast_threadsafe({"type": "reload", "key": v["key"]})

    def _dev_manifest_errors(self, repo: str, errors: list[ManifestError]) -> None:
        self._broadcast_threadsafe(
            {
                "type": "manifestError",
                "repo": repo,
                "errors": [{"path": e.path, "message": e.message} for e in errors],
            }
        )

    # --- composition ----------------------------------------------------------------------

    def visualizers(self) -> list[dict[str, Any]]:
        origin = self.servers.plugin_origin
        out: list[dict[str, Any]] = []
        for v in self.registry.visualizers():
            repo, thumb = v["repo"], v.get("thumbnail")
            values = {p["id"]: p["default"] for p in v["params"]}
            values.update(self.settings.params_for(v["key"]))
            out.append(
                {
                    **v,
                    "values": values,
                    "pageUrl": f"{origin}/v/{repo}/{v['id']}/",
                    "entryUrl": f"{origin}/r/{repo}/{v['entry']}",
                    "thumbnailUrl": f"{origin}/r/{repo}/{thumb}" if thumb else None,
                }
            )
        return out

    def sources(self, apps: Sequence[AudioApp]) -> list[dict[str, str]]:
        out = [{"id": "system", "name": "All audio"}]
        out += [{"id": a.id, "name": a.name} for a in apps]
        out.append({"id": "synthetic:demo", "name": "Demo (synthetic)"})
        if player_available():
            out.append({"id": "player", "name": "Files"})
        return out

    def hello(self, apps: Sequence[AudioApp]) -> dict[str, Any]:
        s = self.settings.data
        return {
            "type": "hello",
            "version": PROTOCOL_VERSION,
            "pluginOrigin": self.servers.plugin_origin,
            "visualizers": self.visualizers(),
            "repos": self.registry.repos(),
            "settings": {k: v for k, v in s.items() if k not in ("params", "window")},
            "sources": self.sources(apps),
            "activeSource": self._active_source,
            "active": s["active"],
            "dev": self.dev,
            "refreshHz": self._refresh_hz,
            "scale": self._scale,
            "hostUnloads": self._unload is not None,
            "keepLoaded": self._keep_loaded,
            **self.media.hello_fields(),
        }

    # --- control channel ------------------------------------------------------------------

    def _on_connect(self, client: TextSocket) -> None:
        self._spawn(self._greet(client))

    async def _greet(self, client: TextSocket) -> None:
        apps = await asyncio.to_thread(audio_apps)
        if self._hyprland is not None:  # the first plugin is created on hello: its size cap
            self._scale = await self._read_scale(self._hyprland)
        await self.servers.control.send_json(client, self.hello(apps))
        await self.servers.control.send_json(client, self._window_visibility())
        if client not in self.servers.control.clients:  # released or gone: they are the next one's
            return
        notices, self._notices = self._notices, []
        for msg in notices:
            await self.servers.control.send_json(client, msg)

    def set_window_visible(self, visible: bool) -> None:
        """On the loop: the window went on or off screen. Tells the shell, which pauses or
        resumes its plugins (docs/protocols.md §4 `windowVisibility`)."""
        if visible == self._window_visible:
            return
        self._window_visible = visible
        if visible and self.pipeline is not None and self.servers.control.client_count:
            self.pipeline.resume()  # a fresh frame now, not at a silent stream's next keepalive
        self._spawn(self.servers.control.broadcast_json(self._window_visibility()))
        if visible:
            self._read_monitor_soon()
        self._follow_hidden()

    def set_window_minimized(self, minimized: bool) -> None:
        """On the loop: GTK says the window was minimized or restored."""
        self._minimized = minimized
        self._follow_hidden()

    def window_closing(self) -> None:
        """On the loop: the window is about to go. A closed window reads as visible (no doubt
        counts as hidden), which must not reload its page, and a page going silent is no hang."""
        self._closing = True
        if self._unload is not None:
            self._unload.close()

    def _follow_hidden(self) -> None:
        if self._unload is not None:
            self._unload.set_hidden(self._minimized or not self._window_visible)

    async def _still_hidden(self) -> bool:
        """Asked right before the web process is ended; any doubt means visible."""
        if self._minimized or self._hyprland is None:
            return True
        return await self._hyprland.confirm_hidden()

    @property
    def _keep_loaded(self) -> bool:
        """This run unloads nothing: the developer is inspecting it, or it is being measured."""
        return self.dev or self.bench is not None

    def _must_keep_the_page(self) -> bool:
        installing = self._fetching > 0 or self._install_prompt is not None
        return self._keep_loaded or installing

    def _refresh_unload(self) -> None:
        if self._unload is not None:
            self._unload.refresh()

    def _window_visibility(self) -> dict[str, Any]:
        return {"type": "windowVisibility", "visible": self._window_visible}

    def _on_hang(self) -> None:
        """No heartbeat for 2 s: a plugin froze the shared WebContent process (spike), or the
        computer is too busy to run it. Kill-and-reset; the active visualizer is disabled only if
        it was already showing at a hang at most `RECOVER_INTERVAL_S` ago.

        This cannot loop: within that time each visualizer gets one restart and one disable, and
        a page with nothing left to disable gets one reload."""
        if self._closing:
            return
        now = self._clock()
        self._hang_reloads = {
            k: t for k, t in self._hang_reloads.items() if now - t <= RECOVER_INTERVAL_S
        }
        # `active` can still name a disabled one: the reloaded shell hasn't said what it shows.
        key: str | None = self.settings.data["active"]
        if key not in {v["key"] for v in self.registry.visualizers() if not v["disabled"]}:
            key = None
        again = key in self._hang_reloads
        if again and key is None:
            log.warning("shell stopped responding again with nothing to disable; not reloading")
            return
        self._hang_reloads[key] = now
        if key is None:
            log.warning("shell stopped responding; recovering")
        elif again:
            self.registry.disable(key)
            self._notices.append(
                {
                    "type": "disabled",
                    "key": key,
                    "reason": "It froze the window, so Tidalviz reloaded without it.",
                }
            )
            log.warning("shell stopped responding again; disabled %s and recovering", key)
        else:
            self._notices.append({"type": "status", "level": "warn", "text": RESTARTED_TEXT})
            log.warning("shell stopped responding; recovering (showing %s)", key)
        # The kill is only queued for the GUI thread: the page may still be heard until then.
        self.servers.control.release()
        self.window.recover_webview()

    def _on_client_count(self, n: int) -> None:
        if self.pipeline is not None:
            if n:
                self.pipeline.resume()
            else:
                self.pipeline.pause()
        if not n and self._install_prompt is not None:  # the prompt went with its page
            self._install_prompt = None
            self._refresh_unload()

    def _on_message(self, client: TextSocket, msg: dict[str, Any]) -> None:
        if self.bench is not None:
            self.bench.add(msg)
        match msg["type"]:
            case "select":
                self.settings.update({"active": msg["key"]})
            case "params":
                self.settings.set_params(msg["key"], msg["values"])
            case "perf":
                self._log_rate(msg["key"], msg["fps"], msg["throttled"])
                self._maybe_click(msg["throttled"] and msg["clickable"])
            case "unthrottle":
                self._click_new_plugin()
            case "onsetSeen":
                self._onset_seen(msg["frameIndex"])
            case "setSource":
                self._spawn(self._set_source(msg["id"]))
            case "enable":
                self.registry.enable(msg["key"])
                self._hang_reloads.pop(msg["key"], None)  # the user's say: a clean slate
                self._spawn(self._broadcast_visualizers())
            case "settings":
                self.settings.update({k: v for k, v in msg.items() if k in SHELL_SETTINGS})
                self._refresh_unload()
            case "install":
                self._spawn(self._prompt(self.registry.prepare_install, msg["url"]))
            case "update":
                self._spawn(self._prompt(self.registry.update, msg["repo"]))
            case "installConfirm":
                self._spawn(self._confirm(msg["id"], msg["accept"]))
            case "rollback":
                self._spawn(self._registry_op("Rollback", self.registry.rollback, msg["repo"]))
            case "remove":
                repo, gone = msg["repo"], self._forget_hangs
                self._spawn(self._registry_op("Remove", self.registry.remove, repo, gone))
            case "openPermissions":
                if PERMISSIONS_URL is not None:
                    self._open_url(PERMISSIONS_URL)
            case "addFolder":
                self._spawn(self._add_folder(msg.get("path")))
            case "window":
                self._window_action(msg["action"])
            case "transport" | "playerOpen" | "playerSelect" | "playerClear":
                self.media.handle(msg)
            case _:
                pass

    def _log_rate(self, key: str, fps: float, throttled: bool) -> None:
        if throttled != self._throttled:
            self._throttled = throttled
            log.info("%s %s at %.0f fps", key, "throttled" if throttled else "running", fps)

    def _maybe_click(self, wanted: bool) -> None:
        """Lift WebKit's 20 Hz throttle on a fresh plugin iframe with one native click. The
        shell judges the throttle (active iframe only, against its fps cap) and whether a
        click would reach the iframe."""
        now = asyncio.get_running_loop().time()
        if wanted and now - self._last_click >= CLICK_INTERVAL_S:
            self._last_click = now
            self.window.click_plugin()

    def _click_new_plugin(self) -> None:
        """The shell asks once per new iframe. Kept apart from `_maybe_click`'s limit, so
        neither path can use up the other's click."""
        now = asyncio.get_running_loop().time()
        if now - self._last_early_click >= EARLY_CLICK_INTERVAL_S:
            self._last_early_click = now
            self.window.click_plugin()

    def _window_action(self, action: str) -> None:
        actions = {
            "fullscreen": self.window.fullscreen,
            "floatOnTop": self.window.float_on_top,
            "borderless": self.window.borderless,
            "quit": self.window.quit,
        }
        if (fn := actions.get(action)) is not None:
            fn()
        persisted = {"borderless": "borderless", "floatOnTop": "onTop"}
        if (key := persisted.get(action)) is not None:
            self.settings.update({key: not self.settings.data[key]})

    async def _broadcast_visualizers(self) -> None:
        await self.servers.control.broadcast_json(
            {
                "type": "visualizers",
                "visualizers": self.visualizers(),
                "repos": self.registry.repos(),
            }
        )

    async def _set_source(
        self, source_id: str, *, persist: bool = True, report: bool = True
    ) -> SourceSwitch:
        """Switch the active source. Only the user's own choice in the shell is saved
        (``persist``); a switch made for files handed to the host is for this run only.

        A refusal is reported to the shell here with one fixed status, unless ``report`` is False
        (the caller words it). SUPERSEDED means a newer choice (or the shutdown) took over before
        this one finished: never reported, since it is not an error."""
        self._source_request += 1
        request = self._source_request
        apps = await asyncio.to_thread(audio_apps)  # one listing for the source and the broadcast
        if request != self._source_request or self._closing:
            return SourceSwitch.SUPERSEDED
        if source_id == "player" and player_available():
            try:
                await asyncio.to_thread(load_player)  # first use: imports GStreamer, off the loop
            except ValueError as e:
                # Never forward library text to the shell (docs/protocols.md §4 `status`).
                log.warning("the file player could not start: %s", e)
                if request != self._source_request or self._closing:
                    return SourceSwitch.SUPERSEDED
                if report:
                    await self._send_media(
                        {"type": "status", "level": "error", "text": PLAYER_NO_START}
                    )
                return SourceSwitch.NO_ENGINE
            if request != self._source_request or self._closing:
                return SourceSwitch.SUPERSEDED
        try:
            source = make_source(source_id, apps, root=self._root)
        except ValueError:
            if report:
                await self.servers.control.broadcast_json(
                    {
                        "type": "status",
                        "level": "error",
                        "text": f"Unknown audio source: {source_id}",
                    }
                )
            return SourceSwitch.REFUSED
        if self.pipeline is not None:
            self.pipeline.switch_source(source)
        self.media.bind(source)
        self._active_source = source_id
        if persist:
            self.settings.update({"source": source_id})
        await self.servers.control.broadcast_json(
            {
                "type": "sources",
                "sources": self.sources(apps),
                "active": source_id,
                "transport": self.media.supported,
            }
        )
        await self.media.announce()
        return SourceSwitch.SWITCHED

    def _onset_seen(self, index: int) -> None:
        now = time.monotonic()
        for i, host_time in reversed(self._onsets):
            if i == index:
                self._latency_ms.append((now - host_time) * 1000)
                return

    def stats(self) -> dict[str, Any]:
        p = self.pipeline.stats() if self.pipeline is not None else None
        out: dict[str, Any] = {
            "type": "stats",
            "hostCpu": self._process.cpu_percent(None),
            "rssMb": self._process.memory_info().rss / 1e6,
            "analysisMsP50": p.analysis_ms_p50 if p else 0.0,
            "captureToSendMsP95": p.capture_to_send_ms_p95 if p else 0.0,
            "droppedFrames": (p.dropped_frames if p else 0) + self.servers.hub.total_dropped,
        }
        if self._latency_ms:
            out["latencyMsP95"] = float(np.percentile(self._latency_ms, 95))
        return out

    async def _stats_loop(self) -> None:
        while True:
            await asyncio.sleep(STATS_INTERVAL_S)
            if self.servers.control.client_count:
                await self.media.tick()
                await self._follow_display()
                stats = self.stats()
                if self.bench is not None:
                    self.bench.add(stats)
                await self.servers.control.broadcast_json(stats)

    def _read_monitor_soon(self) -> None:
        """Just shown, or moved: don't wait for the stats tick. A reading answers with the one
        before it, and GTK may learn of the move after Hyprland tells us, so read a few times.
        One schedule at a time: asked again while it runs, it starts over."""
        self._monitor_reads_left = len(MONITOR_READS_S)
        if self._monitor_task is None or self._monitor_task.done():
            self._monitor_task = self._spawn(self._follow_monitor())

    async def _follow_monitor(self) -> None:
        while self._monitor_reads_left:  # only _read_monitor_soon adds to it
            await asyncio.sleep(MONITOR_READS_S[-self._monitor_reads_left])
            self._monitor_reads_left -= 1
            if self.servers.control.client_count:
                await self._follow_display()

    async def _read_scale(self, hyprland: "HyprlandWatcher") -> float:
        """Ask Hyprland, waiting at most `SCALE_WAIT_S`; else the last known scale. A read costs
        under 1 ms of CPU, so the stats tick does one while the window is shown."""
        try:
            async with asyncio.timeout(SCALE_WAIT_S):
                return await hyprland.read_scale()
        except TimeoutError:
            log.debug("Hyprland did not answer within %s s", SCALE_WAIT_S)
            return hyprland.scale

    async def _follow_display(self) -> None:
        """The window may have moved to another monitor: the shell caps fps on a slow one and
        the canvas size on a fractionally scaled one. Not while hidden: Hyprland parks a hidden
        window on whichever monitor has focus, and a cap taken from there would outlast the
        return."""
        if not self._window_visible:
            return
        hz = self.window.refresh_hz()
        scale = self._scale
        if self._hyprland is not None:  # a move or a new scale may post no event: ask
            scale = await self._read_scale(self._hyprland)
        if (hz, scale) != (self._refresh_hz, self._scale):
            self._refresh_hz, self._scale = hz, scale
            await self.servers.control.broadcast_json(
                {"type": "display", "refreshHz": hz, "scale": scale}
            )

    # --- installs (blocking registry work runs in a thread) --------------------------------

    async def _send_media(self, msg: dict[str, Any]) -> None:
        """Player messages. A status with no shell connected (the files given on the command line
        are opened before the window exists) waits for the next shell instead of being lost."""
        if msg["type"] == "status" and not self.servers.control.client_count:
            if len(self._notices) < MAX_NOTICES:
                self._notices.append(msg)
            return
        await self.servers.control.broadcast_json(msg)

    async def open_paths(self, paths: Sequence[Path]) -> None:
        """Play these files (and folders) now: the queue is replaced. Switches to the player when
        another source is active, as a `setSource` from the shell would, but for this run only
        (the saved source is the user's own choice). Called by the first launch for its
        command-line paths and by the instance listener for a second launch's."""
        failed = {"type": "status", "level": "error", "text": "Could not open the chosen files"}
        try:
            if self._closing:
                return
            if not player_available():
                await self._send_media(
                    {
                        "type": "status",
                        "level": "warn",
                        "text": "Cannot open files: the file player needs GStreamer",
                    }
                )
                return
            if await self.media.open_files(paths, replace=True):
                return
            switch = await self._set_source("player", persist=False, report=False)
            if switch is SourceSwitch.SUPERSEDED:
                return  # a newer choice took over: not an error, nothing to say
            if switch is SourceSwitch.NO_ENGINE:
                await self._send_media(
                    {"type": "status", "level": "error", "text": PLAYER_NO_START}
                )
                return
            if switch is SourceSwitch.REFUSED:
                await self._send_media(failed)
                return
            if self._closing:
                return
            if not await self.media.open_files(paths, replace=True) and not self._closing:
                await self._send_media(failed)
        except Exception:
            log.exception("opening handed-over files failed")
            if not self._closing:
                await self._send_media(failed)

    async def _send_all(self, msg: dict[str, Any]) -> None:
        await self.servers.control.broadcast_json(msg)

    async def _prompt(self, prepare: Callable[[str], PendingInstall], arg: str) -> None:
        """Fetch + validate, then show the trust prompt (install and update share this)."""
        self._fetching += 1
        self._refresh_unload()
        try:
            await self._fetch_and_prompt(prepare, arg)
        finally:
            self._fetching -= 1
            self._refresh_unload()

    async def _fetch_and_prompt(self, prepare: Callable[[str], PendingInstall], arg: str) -> None:
        try:
            pending = await asyncio.to_thread(prepare, arg)
        except Exception as e:  # user-facing boundary: report, don't crash the loop
            log.warning("install of %s failed: %s", arg, e)
            await self._send_all({"type": "installResult", "id": "", "ok": False, "error": str(e)})
            return
        if self.servers.control.client_count:
            self._install_prompt = pending.id
        await self._send_all(
            {
                "type": "installPrompt",
                "id": pending.id,
                "url": pending.spec.url,
                "commit": pending.commit,
                "visualizers": [{"id": v["id"], "name": v["name"]} for v in pending.visualizers],
            }
        )

    async def _confirm(self, pending_id: str, accept: bool) -> None:
        try:
            await self._answer_install(pending_id, accept)
        finally:
            if self._install_prompt == pending_id:
                self._install_prompt = None
                self._refresh_unload()

    async def _answer_install(self, pending_id: str, accept: bool) -> None:
        if not accept:
            await asyncio.to_thread(self.registry.cancel_install, pending_id)
            await self._send_all(
                {"type": "installResult", "id": pending_id, "ok": False, "error": "Cancelled"}
            )
            return
        try:
            await asyncio.to_thread(self.registry.confirm_install, pending_id)
        except Exception as e:
            await self._send_all(
                {"type": "installResult", "id": pending_id, "ok": False, "error": str(e)}
            )
            return
        await self._send_all({"type": "installResult", "id": pending_id, "ok": True})
        await self._broadcast_visualizers()

    def _forget_hangs(self, repo: str) -> None:
        """A removed repo's visualizers start afresh if they are added back."""
        self._hang_reloads = {
            k: t for k, t in self._hang_reloads.items() if not (k or "").startswith(f"{repo}/")
        }

    async def _registry_op(
        self,
        what: str,
        fn: Callable[[str], Any],
        repo: str,
        then: Callable[[str], None] | None = None,  # on success, before the new list goes out
    ) -> None:
        try:
            await asyncio.to_thread(fn, repo)
        except Exception as e:
            await self._send_all(
                {"type": "status", "level": "error", "text": f"{what} failed: {e}"}
            )
            return
        if then is not None:
            then(repo)
        await self._broadcast_visualizers()

    async def _add_folder(self, path: str | None) -> None:
        if path is None:
            path = await asyncio.to_thread(self.window.pick_folder)
            if path is None:
                return
        try:
            key = await asyncio.to_thread(self.registry.add_dev_folder, Path(path))
        except Exception as e:
            await self._send_all(
                {"type": "status", "level": "error", "text": f"Add folder failed: {e}"}
            )
            return
        self.watcher.add(key, Path(path))
        await self._broadcast_visualizers()
