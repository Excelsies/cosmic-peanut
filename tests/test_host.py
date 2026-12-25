"""The host core: control messages, persistence, frames, window actions (no GUI)."""

import asyncio
import contextlib
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiohttp
import pytest
import pytest_asyncio

from tests.test_hyprland import MONITORS
from tests.test_hyprland import client as hyprland_client
from tests.test_hyprland_watcher import FakeHyprland
from tidalviz.host import Host

REPO = Path(__file__).resolve().parent.parent
BUILTINS = [REPO / "plugins" / "builtin", REPO / "plugins" / "template"]


class FakeWindow:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.hz = 60.0

    def refresh_hz(self) -> float:
        return self.hz

    def fullscreen(self) -> None:
        self.calls.append("fullscreen")

    def float_on_top(self) -> None:
        self.calls.append("floatOnTop")

    def borderless(self) -> None:
        self.calls.append("borderless")

    def quit(self) -> None:
        self.calls.append("quit")

    def click_plugin(self) -> None:
        self.calls.append("click")

    def recover_webview(self) -> None:
        self.calls.append("recover")

    def pick_folder(self) -> str | None:
        return None


class Shell:
    """A test stand-in for the web shell: one control WebSocket."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws
        self.frames = 0

    async def send(self, msg: dict[str, Any]) -> None:
        await self.ws.send_str(json.dumps(msg))

    async def next_json(self, type_: str, timeout: float = 3.0) -> dict[str, Any]:
        async with asyncio.timeout(timeout):
            while True:
                m = await self.ws.receive()
                if m.type == aiohttp.WSMsgType.BINARY:
                    self.frames += 1
                    continue
                if m.type != aiohttp.WSMsgType.TEXT:
                    raise AssertionError(f"socket closed: {m.type}")
                data = json.loads(m.data)
                if data["type"] == type_:
                    return data

    async def count_frames(self, seconds: float) -> int:
        n = 0
        end = asyncio.get_running_loop().time() + seconds
        while (left := end - asyncio.get_running_loop().time()) > 0:
            try:
                m = await self.ws.receive(timeout=left)
            except TimeoutError:
                break
            if m.type == aiohttp.WSMsgType.BINARY:
                n += 1
        return n


@pytest.fixture
def window() -> FakeWindow:
    return FakeWindow()


@pytest_asyncio.fixture
async def host(tmp_path: Path, window: FakeWindow) -> AsyncIterator[Host]:
    h = Host(
        root=tmp_path / "home", builtin_dirs=BUILTINS, source_id="synthetic:demo", window=window
    )
    await h.start()
    yield h
    await h.stop()


@pytest_asyncio.fixture
async def http() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as s:
        yield s


async def visibility_until(shell: "Shell", visible: bool, timeout: float = 3.0) -> dict[str, Any]:
    """The first `windowVisibility` message with this value. The host may send the same state
    twice around a connect (a broadcast and greet's own message), so a test must not take the next
    message as the answer to what it just did."""
    async with asyncio.timeout(timeout):
        while True:
            msg = await shell.next_json("windowVisibility", timeout=timeout)
            if msg["visible"] is visible:
                return msg


async def connect(host: Host, http: aiohttp.ClientSession) -> Shell:
    s = host.servers
    ws = await http.ws_connect(f"{s.shell_origin}/ws?token={s.token}", origin=s.shell_origin)
    return Shell(ws)


@pytest.mark.asyncio
async def test_hello_describes_builtins_with_urls_and_default_values(host: Host, http):
    shell = await connect(host, http)
    hello = await shell.next_json("hello")
    assert hello["version"] == 1 and hello["pluginOrigin"] == host.servers.plugin_origin
    viz = {v["key"]: v for v in hello["visualizers"]}
    assert {"builtin/bars", "builtin/undertow", "builtin/orbit"} <= viz.keys()
    bars = viz["builtin/bars"]
    assert bars["pageUrl"] == f"{host.servers.plugin_origin}/v/builtin/bars/"
    assert bars["entryUrl"].startswith(f"{host.servers.plugin_origin}/r/builtin/")
    assert bars["thumbnailUrl"].startswith(f"{host.servers.plugin_origin}/r/builtin/")
    assert bars["values"] == {p["id"]: p["default"] for p in bars["params"]}
    assert hello["settings"]["reduceFlashing"] is True
    assert hello["activeSource"] == "synthetic:demo"
    assert {"id": "system", "name": "All audio"} in hello["sources"]


@pytest.mark.asyncio
async def test_select_and_params_persist_across_restarts(tmp_path: Path, window: FakeWindow, http):
    root = tmp_path / "home"
    h = Host(root=root, builtin_dirs=BUILTINS, source_id="synthetic:demo", window=window)
    await h.start()
    shell = await connect(h, http)
    await shell.next_json("hello")
    await shell.send({"type": "select", "key": "builtin/orbit"})
    await shell.send({"type": "params", "key": "builtin/bars", "values": {"mirror": True}})
    await asyncio.sleep(0.1)
    await shell.ws.close()
    await h.stop()

    h2 = Host(root=root, builtin_dirs=BUILTINS, source_id="synthetic:demo", window=window)
    await h2.start()
    try:
        hello = await (await connect(h2, http)).next_json("hello")
        assert hello["active"] == "builtin/orbit"
        bars = next(v for v in hello["visualizers"] if v["key"] == "builtin/bars")
        assert bars["values"]["mirror"] is True
    finally:
        await h2.stop()


@pytest.mark.asyncio
async def test_frames_stream_while_a_shell_is_connected(host: Host, http):
    shell = await connect(host, http)
    await shell.next_json("hello")
    n = await shell.count_frames(1.0)
    assert 60 <= n <= 110  # ~94 frames/s from the synthetic source


@pytest.mark.asyncio
async def test_the_monitor_refresh_rate_follows_the_window(host: Host, window: FakeWindow, http):
    shell = await connect(host, http)
    assert (await shell.next_json("hello"))["refreshHz"] == 0  # not read yet
    assert (await shell.next_json("display", timeout=2.5))["refreshHz"] == 60.0
    window.hz = 30.0  # moved to a 30 Hz monitor
    assert (await shell.next_json("display", timeout=2.5))["refreshHz"] == 30.0
    assert (await (await connect(host, http)).next_json("hello"))["refreshHz"] == 30.0


class LateReadWindow(FakeWindow):
    """Like GtkWindow: each call answers with the reading the call before it queued."""

    def __init__(self, hz: float) -> None:
        super().__init__()
        self.hz = hz  # the monitor the window is on
        self.read = 0.0

    def refresh_hz(self) -> float:
        self.calls.append("read")
        answer, self.read = self.read, self.hz
        return answer


async def started_host(tmp_path: Path, window: FakeWindow, **options: Any) -> Host:
    h = Host(
        root=tmp_path / "home",
        builtin_dirs=BUILTINS,
        source_id="synthetic:demo",
        window=window,
        **options,
    )
    await h.start()
    return h


@pytest.mark.asyncio
async def test_a_hidden_window_keeps_the_refresh_rate_it_was_drawing_at(
    tmp_path: Path, http, monkeypatch: pytest.MonkeyPatch
):
    """Hyprland parks a hidden window on the focused monitor. Following it there capped the fps
    to that monitor's rate, and the plugin kept it for a second or two after coming back."""
    monkeypatch.setattr("tidalviz.host.STATS_INTERVAL_S", 0.05)
    window = LateReadWindow(280.0)
    h = await started_host(tmp_path, window)
    try:
        shell = await connect(h, http)
        await shell.next_json("hello")
        assert (await shell.next_json("display"))["refreshHz"] == 280.0
        h.set_window_visible(False)
        window.hz = 30.0
        with pytest.raises(TimeoutError):
            await shell.next_json("display", timeout=0.5)
        window.hz = 280.0
        h.set_window_visible(True)
        with pytest.raises(TimeoutError):
            await shell.next_json("display", timeout=0.8)
    finally:
        await h.stop()


@pytest.mark.asyncio
async def test_a_window_shown_on_another_monitor_is_followed_at_once(
    tmp_path: Path, http, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("tidalviz.host.STATS_INTERVAL_S", 30.0)  # no tick during this test
    window = LateReadWindow(280.0)
    h = await started_host(tmp_path, window)
    try:
        shell = await connect(h, http)
        await shell.next_json("hello")
        h.set_window_visible(False)
        window.hz = 30.0
        h.set_window_visible(True)
        async with asyncio.timeout(1.0):
            while (await shell.next_json("display"))["refreshHz"] != 30.0:
                pass
    finally:
        await h.stop()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="Hyprland is Linux-only")
async def test_under_hyprland_a_move_between_shown_workspaces_is_followed_at_once(
    tmp_path: Path, http, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("tidalviz.host.STATS_INTERVAL_S", 30.0)
    runtime = Path(tempfile.mkdtemp(prefix="xdg"))  # short: AF_UNIX paths are limited
    hypr = FakeHyprland(runtime / "hypr" / "sig")
    hypr.folder.mkdir(parents=True)
    hypr.clients = [hyprland_client(1, pid=os.getpid())]
    await hypr.start()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "sig")
    monkeypatch.delenv("TIDALVIZ_HYPRLAND_VISIBILITY", raising=False)
    window = LateReadWindow(60.0)
    h = await started_host(tmp_path, window, watch_hyprland=True)
    try:
        shell = await connect(h, http)
        await shell.next_json("hello")
        async with asyncio.timeout(2.0):  # the watcher's first look
            while (await shell.next_json("display"))["refreshHz"] != 60.0:
                pass
        await asyncio.sleep(0.8)  # that look's readings are over
        window.hz = 144.0
        await hypr.emit("movewindowv2>>0x1,1,1")
        async with asyncio.timeout(1.0):
            assert (await shell.next_json("display"))["refreshHz"] == 144.0
    finally:
        await h.stop()
        await hypr.close()
        shutil.rmtree(runtime, ignore_errors=True)


@pytest.mark.asyncio
async def test_many_looks_at_once_read_the_monitor_on_one_schedule(
    tmp_path: Path, http, monkeypatch: pytest.MonkeyPatch
):
    """Every Hyprland event burst asks for the readings; they must not pile up."""
    monkeypatch.setattr("tidalviz.host.STATS_INTERVAL_S", 30.0)
    window = LateReadWindow(60.0)
    h = await started_host(tmp_path, window)
    try:
        shell = await connect(h, http)
        await shell.next_json("hello")
        for _ in range(20):
            h.set_window_visible(False)
            h.set_window_visible(True)
        await shell.count_frames(1.0)
        assert window.calls.count("read") == 4
        h.set_window_visible(False)  # a later one starts over
        h.set_window_visible(True)
        await shell.count_frames(0.3)  # into the schedule's last pause
        h.set_window_visible(False)
        h.set_window_visible(True)  # and starts it again from the top
        await shell.count_frames(1.4)
        assert 4 + 7 <= window.calls.count("read") <= 4 + 8
    finally:
        await h.stop()


def perf(fps: float, *, throttled: bool = False, clickable: bool | None = None) -> dict[str, Any]:
    return {
        "type": "perf",
        "key": "builtin/bars",
        "fps": fps,
        "frameMsP50": 1.0,
        "frameMsP99": 2.0,
        "pluginMsP50": 0.1,
        "shellMs": 0.0,
        "renderScale": 1.0,
        "dropped": 0,
        "throttled": throttled,
        "clickable": throttled if clickable is None else clickable,
    }


@pytest.mark.asyncio
async def test_throttled_plugin_fps_triggers_one_native_click(host: Host, window: FakeWindow, http):
    shell = await connect(host, http)
    await shell.next_json("hello")
    await shell.send(perf(20, throttled=True))  # WebKit's non-interacted cross-origin iframe rate
    await shell.send(perf(20, throttled=True))  # rate-limited: no second click right away
    await shell.send(perf(60))
    await asyncio.sleep(0.2)
    assert window.calls.count("click") == 1


@pytest.mark.asyncio
async def test_a_capped_rate_the_shell_does_not_call_throttled_is_never_clicked(
    host: Host, window: FakeWindow, http
):
    shell = await connect(host, http)
    await shell.next_json("hello")
    await shell.send(perf(30))  # Battery's 30 fps cap, or a non-active slot
    await asyncio.sleep(0.2)
    assert window.calls.count("click") == 0


async def clicks_after(shell: Shell, window: FakeWindow, *messages: dict[str, Any]) -> int:
    for msg in messages:
        await shell.send(msg)
    await asyncio.sleep(0.05)
    return window.calls.count("click")


UNTHROTTLE = {"type": "unthrottle", "key": "builtin/bars"}


@pytest.mark.asyncio
async def test_a_held_plugin_behind_a_panel_is_logged_throttled_and_clicked_once_uncovered(
    host: Host, window: FakeWindow, http, caplog: pytest.LogCaptureFixture
):
    caplog.set_level("INFO", logger="tidalviz.host")
    shell = await connect(host, http)
    await shell.next_json("hello")
    assert await clicks_after(shell, window, perf(30, throttled=True, clickable=False)) == 0
    assert "builtin/bars throttled at 30 fps" in caplog.messages
    assert await clicks_after(shell, window, perf(30, throttled=True, clickable=True)) == 1


@pytest.mark.asyncio
async def test_a_new_plugin_is_clicked_at_once_even_right_after_another_click(
    host: Host, window: FakeWindow, http
):
    shell = await connect(host, http)
    await shell.next_json("hello")
    assert await clicks_after(shell, window, perf(30, throttled=True)) == 1
    assert await clicks_after(shell, window, UNTHROTTLE) == 2
    await asyncio.sleep(0.15)  # a second switch 200 ms after the first
    assert await clicks_after(shell, window, UNTHROTTLE) == 3


@pytest.mark.asyncio
async def test_a_burst_of_early_click_requests_makes_one_click(
    host: Host, window: FakeWindow, http
):
    shell = await connect(host, http)
    await shell.next_json("hello")
    assert await clicks_after(shell, window, *[UNTHROTTLE] * 20) == 1


@pytest.mark.asyncio
async def test_a_lost_early_click_does_not_delay_the_perf_path(
    host: Host, window: FakeWindow, http
):
    shell = await connect(host, http)
    await shell.next_json("hello")
    assert await clicks_after(shell, window, UNTHROTTLE) == 1
    assert await clicks_after(shell, window, perf(30, throttled=True)) == 2
    assert await clicks_after(shell, window, perf(30, throttled=True)) == 2  # still every 2 s


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [{"type": "unthrottle"}, {"type": "unthrottle", "key": 1}])
async def test_a_malformed_early_click_request_is_not_clicked(
    host: Host, window: FakeWindow, http, bad: dict[str, Any]
):
    shell = await connect(host, http)
    await shell.next_json("hello")
    assert await clicks_after(shell, window, bad) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "call"),
    [("fullscreen", "fullscreen"), ("floatOnTop", "floatOnTop"), ("borderless", "borderless"),
     ("quit", "quit")],
)  # fmt: skip
async def test_window_actions_reach_the_window(
    host: Host, window: FakeWindow, http, action: str, call: str
):
    shell = await connect(host, http)
    await shell.next_json("hello")
    await shell.send({"type": "window", "action": action})
    await asyncio.sleep(0.2)
    assert window.calls == [call]


def write_dev_plugin(folder: Path) -> None:
    (folder / "src").mkdir(parents=True)
    (folder / "tidalviz.json").write_text(
        json.dumps(
            {
                "apiVersion": 1,
                "visualizers": [
                    {"id": "pulse", "name": "Pulse", "entry": "src/main.js", "renderer": "2d"}
                ],
            }
        )
    )
    (folder / "src" / "main.js").write_text("export default () => ({ frame() {} });\n")


@pytest.mark.asyncio
async def test_dev_folder_becomes_active_and_hot_reloads(tmp_path: Path, window: FakeWindow, http):
    folder = tmp_path / "my-viz"
    write_dev_plugin(folder)
    h = Host(
        root=tmp_path / "home", builtin_dirs=BUILTINS, source_id="synthetic:demo", window=window
    )
    key = h.use_dev_folder(folder)
    await h.start()
    try:
        shell = await connect(h, http)
        hello = await shell.next_json("hello")
        assert hello["active"] == key and key.endswith("/pulse")
        assert next(v for v in hello["visualizers"] if v["key"] == key)["dev"] is True
        await asyncio.sleep(0.3)  # let the watcher start
        (folder / "src" / "main.js").write_text("export default () => ({ frame() {} }); // v2\n")
        reload = await shell.next_json("reload", timeout=2.0)
        assert reload["key"] == key
    finally:
        await h.stop()


@pytest.mark.asyncio
async def test_missed_heartbeats_restart_the_active_visualizer_then_disable_it(
    tmp_path: Path, window: FakeWindow, http
):
    h = Host(
        root=tmp_path / "home",
        builtin_dirs=BUILTINS,
        source_id="synthetic:demo",
        window=window,
        hang_after=0.3,
    )
    await h.start()
    try:
        shell = await connect(h, http)
        await shell.next_json("hello")
        await shell.send({"type": "select", "key": "builtin/orbit"})
        await asyncio.sleep(0.8)  # no heartbeats: the watchdog fires
        assert window.calls.count("recover") == 1
        await shell.ws.close()

        again = await connect(h, http)  # the reloaded web view reconnects
        hello = await again.next_json("hello")
        orbit = next(v for v in hello["visualizers"] if v["key"] == "builtin/orbit")
        assert orbit["disabled"] is False  # once may be a busy computer: restarted
        assert "restarted" in (await again.next_json("status"))["text"]
        await asyncio.sleep(0.8)  # silent again, well within a minute
        assert window.calls.count("recover") == 2
        await again.ws.close()

        third = await connect(h, http)
        hello = await third.next_json("hello")
        orbit = next(v for v in hello["visualizers"] if v["key"] == "builtin/orbit")
        assert orbit["disabled"] is True
        disabled = await third.next_json("disabled")
        assert disabled["key"] == "builtin/orbit" and "froze" in disabled["reason"]
    finally:
        await h.stop()


@pytest.mark.asyncio
async def test_set_source_switches_capture_and_persists(host: Host, http):
    shell = await connect(host, http)
    await shell.next_json("hello")
    await shell.send({"type": "setSource", "id": "synthetic:click120"})
    msg = await shell.next_json("sources")
    assert msg["active"] == "synthetic:click120"
    assert host.settings.data["source"] == "synthetic:click120"
    assert host.pipeline is not None
    assert getattr(host.pipeline.source, "kind", None) == "click120"


@pytest.mark.asyncio
async def test_saved_app_source_that_is_gone_falls_back_to_system_audio(
    tmp_path: Path, window: FakeWindow, http, monkeypatch: pytest.MonkeyPatch
):
    from tidalviz import host as host_module
    from tidalviz.capture import SyntheticSource
    from tidalviz.settings import Settings

    root = tmp_path / "home"
    Settings(root / "settings.json").update({"source": "app:999999"})
    monkeypatch.setattr(host_module, "list_audio_apps", lambda: [])
    # Stands in for system capture so the test doesn't spawn pw-record / a process tap.
    system = SyntheticSource("silence")
    monkeypatch.setattr(host_module, "system_source", lambda: system)
    h = Host(root=root, builtin_dirs=BUILTINS, window=window)
    await h.start()
    try:
        assert h.pipeline is not None and h.pipeline.source is system
        shell = await connect(h, http)
        hello = await shell.next_json("hello")
        assert hello["activeSource"] == "system"
        status = await shell.next_json("status")
        assert status["level"] == "warn" and "app:999999" in status["text"]
    finally:
        await h.stop()


@pytest.fixture
def player(monkeypatch: pytest.MonkeyPatch) -> list[threading.Thread]:
    """One audio app; records the thread of each listing. Its capture is a synthetic stand-in."""
    from tidalviz import host as host_module
    from tidalviz.capture import AudioApp, SyntheticSource

    threads: list[threading.Thread] = []

    def list_audio_apps() -> list[AudioApp]:
        threads.append(threading.current_thread())
        return [AudioApp(id="app:4242", name="Player", pid=4242)]

    monkeypatch.setattr(host_module, "list_audio_apps", list_audio_apps)
    monkeypatch.setattr(host_module, "app_source", lambda app: SyntheticSource("click120"))
    return threads


@pytest.mark.asyncio
async def test_audio_apps_are_listed_off_the_loop_once_per_hello_and_switch(
    host: Host, http, player: list[threading.Thread]
):
    shell = await connect(host, http)
    hello = await shell.next_json("hello")
    assert {"id": "app:4242", "name": "Player"} in hello["sources"]
    await shell.send({"type": "setSource", "id": "app:4242"})
    msg = await shell.next_json("sources")
    assert msg["active"] == "app:4242" and {"id": "app:4242", "name": "Player"} in msg["sources"]
    assert getattr(host.pipeline.source, "kind", None) == "click120"
    assert len(player) == 2  # pw-dump once for hello, once for the switch
    assert threading.current_thread() not in player


@pytest.mark.asyncio
async def test_the_last_requested_source_wins_when_listings_finish_out_of_order(
    host: Host, http, monkeypatch: pytest.MonkeyPatch
):
    from tidalviz import host as host_module

    release = threading.Event()
    calls = 0

    def list_audio_apps() -> list[Any]:
        nonlocal calls
        calls += 1
        if calls == 2:  # the first switch's listing finishes after the second's
            release.wait(2)
        return []

    monkeypatch.setattr(host_module, "list_audio_apps", list_audio_apps)
    shell = await connect(host, http)
    await shell.next_json("hello")
    await shell.send({"type": "setSource", "id": "synthetic:sine1k"})
    await asyncio.sleep(0.05)
    await shell.send({"type": "setSource", "id": "synthetic:click120"})
    assert (await shell.next_json("sources"))["active"] == "synthetic:click120"
    release.set()
    await asyncio.sleep(0.1)
    assert host.settings.data["source"] == "synthetic:click120"
    assert getattr(host.pipeline.source, "kind", None) == "click120"


@pytest.mark.asyncio
async def test_unknown_source_is_rejected_with_a_status(host: Host, http):
    shell = await connect(host, http)
    await shell.next_json("hello")
    await shell.send({"type": "setSource", "id": "synthetic:nope"})
    status = await shell.next_json("status")
    assert status["level"] == "error"
    assert host._active_source == "synthetic:demo"  # the launch's source; nothing was saved
    assert host.settings.data["source"] == "system"


def test_make_source_rejects_an_app_that_is_not_playing(monkeypatch: pytest.MonkeyPatch):
    import tidalviz.host as host_mod

    monkeypatch.setattr(host_mod, "list_audio_apps", lambda: [])
    with pytest.raises(ValueError):
        host_mod.make_source("app:424242")


@pytest.mark.asyncio
async def test_start_falls_back_to_system_audio_when_the_saved_app_is_gone(
    tmp_path: Path, window: FakeWindow, monkeypatch: pytest.MonkeyPatch
):
    import tidalviz.host as host_mod
    from tidalviz.capture import SyntheticSource

    monkeypatch.setattr(host_mod, "list_audio_apps", lambda: [])
    monkeypatch.setattr(host_mod, "system_source", lambda: SyntheticSource("demo"))
    h = Host(root=tmp_path / "home", builtin_dirs=BUILTINS, source_id="app:424242", window=window)
    await h.start()
    try:
        assert h._active_source == "system"  # this launch only
        assert h.pipeline is not None
    finally:
        await h.stop()


@pytest.mark.asyncio
async def test_enable_reenables_a_disabled_visualizer(host: Host, http):
    host.registry.disable("builtin/bars")
    shell = await connect(host, http)
    await shell.next_json("hello")
    await shell.send({"type": "enable", "key": "builtin/bars"})
    msg = await shell.next_json("visualizers")
    bars = next(v for v in msg["visualizers"] if v["key"] == "builtin/bars")
    assert bars["disabled"] is False


@pytest.mark.asyncio
async def test_settings_persist_only_shell_owned_keys(host: Host, http):
    shell = await connect(host, http)
    await shell.next_json("hello")
    await shell.send(
        {"type": "settings", "quality": "battery", "hudVisible": True, "source": "system"}
    )
    await asyncio.sleep(0.1)
    assert host.settings.data["quality"] == "battery" and host.settings.data["hudVisible"]
    assert host.settings.data["source"] == "system"  # `source` is not a shell setting


@pytest.mark.asyncio
async def test_stats_are_broadcast_with_onset_latency(tmp_path: Path, window: FakeWindow, http):
    h = Host(
        root=tmp_path / "home", builtin_dirs=BUILTINS, source_id="synthetic:click120", window=window
    )
    await h.start()
    try:
        shell = await connect(h, http)
        await shell.next_json("hello")
        # Echo onsetSeen for the first onset frame we receive, like the SDK does.
        async with asyncio.timeout(3):
            while True:
                m = await shell.ws.receive()
                if m.type == aiohttp.WSMsgType.BINARY and m.data[6] & 1:
                    index = int.from_bytes(m.data[8:12], "little")
                    await shell.send({"type": "onsetSeen", "frameIndex": index})
                    break
        stats = await shell.next_json("stats", timeout=2.5)
        for k in ("hostCpu", "rssMb", "analysisMsP50", "captureToSendMsP95", "droppedFrames"):
            assert isinstance(stats[k], (int, float)), k
        assert 0 <= stats["latencyMsP95"] < 50
    finally:
        await h.stop()


@pytest.mark.asyncio
async def test_an_onset_carried_past_a_dropped_frame_is_still_timed(host: Host):
    from tests.test_hub import FakeWs, frame, settle
    from tidalviz.transport.frame import FLAG_ONSET

    slow = FakeWs(gated=True)
    host.servers.hub.add(slow)
    for f in (frame(1), frame(2, flags=FLAG_ONSET), frame(3)):
        host._publish(f)
        await settle()
    assert [i for i, _ in host._onsets] == [2, 3]  # frame 3 reached the shell flagged
    slow.gate.set()
    await host.servers.hub.remove(slow)


# --- install flow (local fixture repos; no network) -----------------------------------------

from tests.test_git_fetch import commit_files, plugin_files  # noqa: E402
from tidalviz.plugins.git import GitFetcher, local_transport  # noqa: E402

VIZ_URL = "https://example.com/me/viz"


@pytest_asyncio.fixture
async def installer(tmp_path: Path, window: FakeWindow) -> AsyncIterator[tuple[Host, Path]]:
    origin = tmp_path / "origin"
    commit_files(origin, plugin_files("waves"), "first")
    home = tmp_path / "home"
    fetcher = GitFetcher(home / "cache", transport=local_transport({VIZ_URL: origin}))
    h = Host(
        root=home, builtin_dirs=BUILTINS, source_id="synthetic:demo", window=window, fetcher=fetcher
    )
    await h.start()
    yield h, origin
    await h.stop()


async def install_via_shell(shell: Shell, accept: bool = True) -> dict[str, Any]:
    await shell.send({"type": "install", "url": VIZ_URL})
    prompt = await shell.next_json("installPrompt")
    await shell.send({"type": "installConfirm", "id": prompt["id"], "accept": accept})
    return prompt


@pytest.mark.asyncio
async def test_install_prompts_then_registers_on_accept(installer, http):
    host, _ = installer
    shell = await connect(host, http)
    await shell.next_json("hello")
    prompt = await install_via_shell(shell)
    assert prompt["url"] == VIZ_URL and len(prompt["commit"]) == 40
    assert [v["id"] for v in prompt["visualizers"]] == ["waves"]
    result = await shell.next_json("installResult")
    assert result == {"type": "installResult", "id": prompt["id"], "ok": True}
    viz = await shell.next_json("visualizers")
    assert any(v["id"] == "waves" for v in viz["visualizers"])


@pytest.mark.asyncio
async def test_declining_the_trust_prompt_installs_nothing(installer, http):
    host, _ = installer
    shell = await connect(host, http)
    await shell.next_json("hello")
    prompt = await install_via_shell(shell, accept=False)
    result = await shell.next_json("installResult")
    assert result["id"] == prompt["id"] and result["ok"] is False
    assert not any(v["id"] == "waves" for v in host.visualizers())


@pytest.mark.asyncio
async def test_bad_url_reports_an_install_error(installer, http):
    host, _ = installer
    shell = await connect(host, http)
    await shell.next_json("hello")
    await shell.send({"type": "install", "url": "git@github.com:me/viz.git"})
    result = await shell.next_json("installResult")
    assert result["ok"] is False and result["error"]


@pytest.mark.asyncio
async def test_update_then_rollback_then_remove(installer, http):
    host, origin = installer
    shell = await connect(host, http)
    await shell.next_json("hello")
    first = await install_via_shell(shell)
    await shell.next_json("installResult")
    await shell.next_json("visualizers")  # the install's broadcast
    repo = next(v["repo"] for v in host.visualizers() if v["id"] == "waves")

    commit_files(origin, {"src/waves.js": "// v2\n"}, "second")
    await shell.send({"type": "update", "repo": repo})
    second = await shell.next_json("installPrompt")
    assert second["commit"] != first["commit"]
    await shell.send({"type": "installConfirm", "id": second["id"], "accept": True})
    await shell.next_json("installResult")
    await shell.next_json("visualizers")  # the update's broadcast

    await shell.send({"type": "rollback", "repo": repo})
    viz = await shell.next_json("visualizers")
    info = next(r for r in viz["repos"] if r["repo"] == repo)
    assert info["commit"] == first["commit"]

    await shell.send({"type": "remove", "repo": repo})
    viz = await shell.next_json("visualizers")
    assert not any(v["repo"] == repo for v in viz["visualizers"])


@pytest.mark.asyncio
async def test_add_folder_with_a_path_registers_a_dev_repo(installer, http, tmp_path: Path):
    host, _ = installer
    folder = tmp_path / "mine"
    write_dev_plugin(folder)
    shell = await connect(host, http)
    await shell.next_json("hello")
    await shell.send({"type": "addFolder", "path": str(folder)})
    viz = await shell.next_json("visualizers")
    assert any(v["id"] == "pulse" and v["dev"] for v in viz["visualizers"])


@pytest.mark.skipif(sys.platform != "darwin", reason="System Settings deep link is macOS-only")
@pytest.mark.asyncio
async def test_open_permissions_opens_the_audio_capture_privacy_pane(
    tmp_path: Path, window: FakeWindow, http
):
    opened: list[str] = []
    h = Host(
        root=tmp_path / "home",
        builtin_dirs=BUILTINS,
        source_id="synthetic:demo",
        window=window,
        open_url=opened.append,
    )
    await h.start()
    try:
        shell = await connect(h, http)
        await shell.next_json("hello")
        await shell.send({"type": "openPermissions"})
        await asyncio.sleep(0.2)
        assert opened == [
            "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
        ]
    finally:
        await h.stop()


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS opens System Settings instead")
@pytest.mark.asyncio
async def test_open_permissions_opens_nothing_where_capture_needs_no_permission(
    tmp_path: Path, window: FakeWindow, http
):
    opened: list[str] = []
    h = Host(
        root=tmp_path / "home",
        builtin_dirs=BUILTINS,
        source_id="synthetic:demo",
        window=window,
        open_url=opened.append,
    )
    await h.start()
    try:
        shell = await connect(h, http)
        await shell.next_json("hello")
        await shell.send({"type": "openPermissions"})
        await asyncio.sleep(0.2)
        assert opened == []
    finally:
        await h.stop()


def test_make_source_resolves_the_platform_capture_source():
    from tidalviz.host import make_source

    name = type(make_source("system")).__name__
    assert name == ("CatapSystemSource" if sys.platform == "darwin" else "PipeWireSystemSource")
    assert type(make_source("synthetic:demo")).__name__ == "SyntheticSource"
    with pytest.raises(ValueError):
        make_source("bogus")


@pytest.mark.asyncio
async def test_plugin_rate_changes_are_logged_once_per_crossing(
    host: Host, http, caplog: pytest.LogCaptureFixture
):
    shell = await connect(host, http)
    await shell.next_json("hello")
    with caplog.at_level("INFO", logger="tidalviz.host"):
        for fps in (21, 22, 60, 61, 20):
            await shell.send(perf(fps, throttled=fps < 25))
        await asyncio.sleep(0.2)
    lines = [r.getMessage() for r in caplog.records if "fps" in r.getMessage()]
    assert lines == [
        "builtin/bars throttled at 21 fps",
        "builtin/bars running at 60 fps",
        "builtin/bars throttled at 20 fps",
    ]


@pytest.mark.asyncio
async def test_bench_mode_activates_the_key_and_records_perf_and_stats(
    tmp_path: Path, window: FakeWindow, http
):
    h = Host(
        root=tmp_path / "home",
        builtin_dirs=BUILTINS,
        source_id="synthetic:demo",
        window=window,
        bench_key="builtin/orbit",
    )
    await h.start()
    try:
        shell = await connect(h, http)
        hello = await shell.next_json("hello")
        assert hello["active"] == "builtin/orbit"
        for _ in range(4):
            await shell.send({**perf(60), "key": "builtin/orbit"})
        await shell.next_json("stats", timeout=2.5)
        assert h.bench is not None
        report = h.bench.report()
        assert report["key"] == "builtin/orbit" and report["reports"] == 2  # after warm-up
        assert report["rssMbMax"] > 0
    finally:
        await h.stop()


@pytest.mark.asyncio
async def test_transparency_is_a_shell_setting_and_borderless_persists(
    host: Host, window: FakeWindow, http
):
    shell = await connect(host, http)
    hello = await shell.next_json("hello")
    assert hello["settings"]["transparent"] is True and hello["settings"]["borderless"] is True
    await shell.send({"type": "settings", "transparent": False})
    await shell.send({"type": "window", "action": "borderless"})
    await asyncio.sleep(0.2)
    assert host.settings.data["transparent"] is False
    assert host.settings.data["borderless"] is False and window.calls == ["borderless"]


@pytest.mark.asyncio
async def test_background_and_visual_opacity_are_shell_settings_that_persist(host: Host, http):
    shell = await connect(host, http)
    hello = await shell.next_json("hello")
    assert hello["settings"]["backgroundOpacity"] == 0
    assert hello["settings"]["visualOpacity"] == 1.0
    await shell.send({"type": "settings", "backgroundOpacity": 0.7, "visualOpacity": 0.4})
    await asyncio.sleep(0.2)
    assert host.settings.data["backgroundOpacity"] == 0.7
    assert host.settings.data["visualOpacity"] == 0.4
    await shell.send({"type": "settings", "visualOpacity": 0.0})
    await asyncio.sleep(0.2)
    assert host.settings.data["visualOpacity"] == 0.4


@pytest.mark.asyncio
async def test_recovery_never_loops(tmp_path: Path, window: FakeWindow, http):
    h = Host(
        root=tmp_path / "home",
        builtin_dirs=BUILTINS,
        source_id="synthetic:demo",
        window=window,
        hang_after=0.2,
    )
    await h.start()
    try:
        for _ in range(3):  # the reloaded page keeps failing to heartbeat
            shell = await connect(h, http)
            await shell.next_json("hello")
            await asyncio.sleep(0.5)
            await shell.ws.close()
        assert window.calls.count("recover") == 1
    finally:
        await h.stop()


@pytest.mark.asyncio
async def test_float_on_top_toggle_persists(host: Host, window: FakeWindow, http):
    shell = await connect(host, http)
    await shell.next_json("hello")
    assert host.settings.data["onTop"] is True
    await shell.send({"type": "window", "action": "floatOnTop"})
    await asyncio.sleep(0.2)
    assert host.settings.data["onTop"] is False and window.calls == ["floatOnTop"]


@pytest.mark.asyncio
async def test_a_hidden_window_gets_no_frames_and_the_shell_is_told(host: Host, http):
    shell = await connect(host, http)
    await shell.next_json("hello")
    assert await shell.next_json("windowVisibility") == {
        "type": "windowVisibility",
        "visible": True,
    }
    host.set_window_visible(False)
    assert await shell.next_json("windowVisibility") == {
        "type": "windowVisibility",
        "visible": False,
    }
    await asyncio.sleep(0.05)  # frames already on the wire
    assert await shell.count_frames(0.5) == 0
    assert not host.pipeline.paused  # analysis keeps running: tempo and gain stay current
    host.set_window_visible(True)
    assert await shell.next_json("windowVisibility") == {
        "type": "windowVisibility",
        "visible": True,
    }
    assert await shell.count_frames(0.5) > 10


@pytest.mark.asyncio
async def test_a_silent_stream_sends_a_fresh_frame_as_soon_as_the_window_is_shown(
    tmp_path: Path, window: FakeWindow, http
):
    h = Host(
        root=tmp_path / "home", builtin_dirs=BUILTINS, source_id="synthetic:silence", window=window
    )
    await h.start()
    try:
        shell = await connect(h, http)
        await shell.next_json("hello")
        # Silence: the connect's frame (maybe already counted under hello), then one a second.
        assert shell.frames + await shell.count_frames(0.2) == 1
        h.set_window_visible(False)
        await asyncio.sleep(1.0)  # the keepalive frame is dropped while hidden
        h.set_window_visible(True)
        assert await shell.count_frames(0.3) == 1  # not at the next keepalive, ~1 s later
    finally:
        await h.stop()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="Hyprland is Linux-only")
async def test_under_hyprland_the_window_follows_its_workspace(
    tmp_path: Path, window: FakeWindow, http, monkeypatch: pytest.MonkeyPatch
):
    runtime = Path(tempfile.mkdtemp(prefix="xdg"))  # short: AF_UNIX paths are limited
    hypr = FakeHyprland(runtime / "hypr" / "sig")
    hypr.folder.mkdir(parents=True)
    hypr.clients = [hyprland_client(21, pid=os.getpid())]  # on a workspace no monitor shows
    await hypr.start()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "sig")
    monkeypatch.delenv("TIDALVIZ_HYPRLAND_VISIBILITY", raising=False)
    h = Host(
        root=tmp_path / "home",
        builtin_dirs=BUILTINS,
        source_id="synthetic:demo",
        window=window,
        watch_hyprland=True,
    )
    await h.start()
    try:
        shell = await connect(h, http)  # a shell connecting later learns the current state
        await shell.next_json("hello")
        # Connected before or after the watcher's first look: `True` may come first, and `False`
        # may come twice (a broadcast and greet's own message).
        assert await visibility_until(shell, False) == {
            "type": "windowVisibility",
            "visible": False,
        }
        hypr.clients = [hyprland_client(1, pid=os.getpid())]
        await hypr.emit("workspacev2>>1,1")
        assert await visibility_until(shell, True) == {"type": "windowVisibility", "visible": True}
    finally:
        await h.stop()
        await hypr.close()
        shutil.rmtree(runtime, ignore_errors=True)


class GatedHyprland(FakeHyprland):
    """A Hyprland that answers no request until `gate` is set: the watcher's first look is held."""

    def __init__(self, folder: Path) -> None:
        super().__init__(folder)
        self.gate = asyncio.Event()

    async def _request(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        await self.gate.wait()
        await super()._request(r, w)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="Hyprland is Linux-only")
async def test_a_watcher_look_between_hello_and_the_visibility_message_sends_it_twice_harmlessly(
    tmp_path: Path, window: FakeWindow, http, monkeypatch: pytest.MonkeyPatch
):
    """The ordering behind a CI flake: the shell is registered for broadcasts as soon as it
    connects, so a first look that lands between greet's two sends gives `hello`, `False` (the
    broadcast), `False` (greet's own). Same state twice: harmless, but a reader that takes the
    next `windowVisibility` as the answer to a later event must not mistake the second one."""
    runtime = Path(tempfile.mkdtemp(prefix="xdg"))
    hypr = GatedHyprland(runtime / "hypr" / "sig")
    hypr.folder.mkdir(parents=True)
    hypr.clients = [hyprland_client(21, pid=os.getpid())]
    await hypr.start()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "sig")
    monkeypatch.delenv("TIDALVIZ_HYPRLAND_VISIBILITY", raising=False)
    h = Host(
        root=tmp_path / "home",
        builtin_dirs=BUILTINS,
        source_id="synthetic:demo",
        window=window,
        watch_hyprland=True,
    )
    await h.start()
    control = h.servers.control
    real_send, real_broadcast = control.send_json, control.broadcast_json
    broadcast_done = asyncio.Event()

    async def broadcast(msg: dict[str, Any]) -> None:
        await real_broadcast(msg)
        if msg["type"] == "windowVisibility":
            broadcast_done.set()

    async def send(client: Any, msg: dict[str, Any]) -> None:
        await real_send(client, msg)
        if msg["type"] == "hello":  # now let the first look happen, and wait for its broadcast
            hypr.gate.set()
            async with asyncio.timeout(3):
                await broadcast_done.wait()

    control.broadcast_json = broadcast  # type: ignore[method-assign]
    control.send_json = send  # type: ignore[method-assign]
    try:
        shell = await connect(h, http)
        await shell.next_json("hello")
        assert await visibility_until(shell, False) == {
            "type": "windowVisibility",
            "visible": False,
        }
        hypr.clients = [hyprland_client(1, pid=os.getpid())]
        await hypr.emit("workspacev2>>1,1")
        assert await visibility_until(shell, True) == {"type": "windowVisibility", "visible": True}
    finally:
        await h.stop()
        await hypr.close()
        shutil.rmtree(runtime, ignore_errors=True)


@pytest.mark.asyncio
async def test_a_stale_saved_app_source_is_replaced_in_settings_so_the_notice_is_not_repeated(
    tmp_path: Path, window: FakeWindow, http, monkeypatch: pytest.MonkeyPatch
):
    from tidalviz import host as host_module
    from tidalviz.capture import SyntheticSource
    from tidalviz.settings import Settings

    root = tmp_path / "home"
    Settings(root / "settings.json").update({"source": "app:999999"})
    monkeypatch.setattr(host_module, "list_audio_apps", lambda: [])
    monkeypatch.setattr(host_module, "system_source", lambda: SyntheticSource("silence"))
    first = Host(root=root, builtin_dirs=BUILTINS, window=window)
    await first.start()
    try:
        shell = await connect(first, http)
        await shell.next_json("hello")
        assert "app:999999" in (await shell.next_json("status"))["text"]  # the notice, this once
    finally:
        await first.stop()
    assert Settings(root / "settings.json").data["source"] == "system"  # healed on disk
    second = Host(root=root, builtin_dirs=BUILTINS, window=window)
    await second.start()
    try:
        assert second._notices == []
    finally:
        await second.stop()


@pytest.mark.asyncio
async def test_a_launch_override_that_is_gone_never_touches_the_saved_source(
    tmp_path: Path, window: FakeWindow, monkeypatch: pytest.MonkeyPatch
):
    from tidalviz import host as host_module
    from tidalviz.capture import SyntheticSource
    from tidalviz.settings import Settings

    root = tmp_path / "home"
    Settings(root / "settings.json").update({"source": "synthetic:demo"})
    monkeypatch.setattr(host_module, "list_audio_apps", lambda: [])
    monkeypatch.setattr(host_module, "system_source", lambda: SyntheticSource("silence"))
    h = Host(root=root, builtin_dirs=BUILTINS, source_id="app:424242", window=window)  # --source
    await h.start()
    try:
        h.settings.update({"quality": "high"})
    finally:
        await h.stop()
    assert Settings(root / "settings.json").data["source"] == "synthetic:demo"


@pytest.mark.asyncio
async def test_select_writes_settings_off_the_loop_and_stop_flushes(
    tmp_path: Path, window: FakeWindow, http, monkeypatch: pytest.MonkeyPatch
):
    import tidalviz.settings as settings_mod

    threads: list[str] = []
    real = settings_mod.atomic_write_json

    def recording(path: Path, obj: Any) -> None:
        threads.append(threading.current_thread().name)
        real(path, obj)

    monkeypatch.setattr(settings_mod, "atomic_write_json", recording)
    root = tmp_path / "home"
    h = Host(root=root, builtin_dirs=BUILTINS, source_id="synthetic:demo", window=window)
    await h.start()
    loop_thread = threading.current_thread().name
    shell = await connect(h, http)
    await shell.next_json("hello")
    await shell.send({"type": "select", "key": "builtin/bars"})
    for _ in range(200):
        if h.settings.data["active"] == "builtin/bars":
            break
        await asyncio.sleep(0.01)
    await h.stop()
    saved = json.loads((root / "settings.json").read_text())
    assert saved["active"] == "builtin/bars"
    assert threads and loop_thread not in threads


@pytest.mark.asyncio
async def test_stop_flushes_settings_even_when_an_earlier_step_raises(
    tmp_path: Path, window: FakeWindow, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "home"
    h = Host(root=root, builtin_dirs=BUILTINS, source_id="synthetic:demo", window=window)
    await h.start()

    def broken() -> None:
        raise RuntimeError("watcher stuck")

    monkeypatch.setattr(h.watcher, "stop", broken)
    h.settings.update({"quality": "battery"})
    with pytest.raises(RuntimeError, match="watcher stuck"):
        await h.stop()
    assert json.loads((root / "settings.json").read_text())["quality"] == "battery"
    monkeypatch.undo()
    await h.stop()  # the failed stop left the rest running; shut it down for real


# --- the monitor's true scale (Hyprland) --------------------------------------------------------


@pytest.mark.asyncio
async def test_without_hyprland_the_monitor_scale_is_unknown(host: Host, http):
    shell = await connect(host, http)
    assert (await shell.next_json("hello"))["scale"] == 0
    assert (await shell.next_json("display", timeout=2.5))["scale"] == 0


@contextlib.asynccontextmanager
async def scaled_hyprland(
    monkeypatch: pytest.MonkeyPatch, folder_type: type[FakeHyprland] = FakeHyprland
) -> AsyncIterator[FakeHyprland]:
    """A Hyprland with this process's window on a monitor at scale 1; `OUT-1` is at 1.5."""
    runtime = Path(tempfile.mkdtemp(prefix="xdg"))  # short: AF_UNIX paths are limited
    hypr = folder_type(runtime / "hypr" / "sig")
    hypr.folder.mkdir(parents=True)
    hypr.clients = [hyprland_client(1, pid=os.getpid())]
    hypr.monitors = [{**MONITORS[0], "scale": 1.0}, {**MONITORS[1], "scale": 1.5}]
    await hypr.start()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "sig")
    monkeypatch.delenv("TIDALVIZ_HYPRLAND_VISIBILITY", raising=False)
    try:
        yield hypr
    finally:
        await hypr.close()
        shutil.rmtree(runtime, ignore_errors=True)


ON_SECOND = {"monitor": 1, "pid": os.getpid()}


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="Hyprland is Linux-only")
async def test_hello_asks_hyprland_for_the_scale_rather_than_wait_for_a_look(
    tmp_path: Path, window: FakeWindow, http, monkeypatch: pytest.MonkeyPatch
):
    """The window is mapped by the time the shell connects, and the first plugin is created on
    `hello`: a cap that came later would resize it."""
    async with scaled_hyprland(monkeypatch) as hypr:
        hypr.clients = []  # the watcher's first look: no window yet
        h = await started_host(tmp_path, window, watch_hyprland=True)
        try:
            async with asyncio.timeout(2):
                while len(hypr.requests) < 2:
                    await asyncio.sleep(0.01)
            hypr.clients = [hyprland_client(4, **ON_SECOND)]
            shell = await connect(h, http)
            assert (await shell.next_json("hello"))["scale"] == 1.5
        finally:
            await h.stop()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="Hyprland is Linux-only")
async def test_a_move_to_a_monitor_with_another_scale_is_told_to_the_shell(
    tmp_path: Path, http, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("tidalviz.host.STATS_INTERVAL_S", 30.0)
    async with scaled_hyprland(monkeypatch) as hypr:
        h = await started_host(tmp_path, LateReadWindow(60.0), watch_hyprland=True)
        try:
            shell = await connect(h, http)
            assert (await shell.next_json("hello"))["scale"] == 1.0
            await asyncio.sleep(0.8)  # the first looks' readings are over
            hypr.clients = [hyprland_client(4, **ON_SECOND)]
            await hypr.emit("movewindowv2>>0x1,4,4")
            async with asyncio.timeout(1.0):
                while (await shell.next_json("display"))["scale"] != 1.5:
                    pass
        finally:
            await h.stop()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="Hyprland is Linux-only")
async def test_a_new_scale_with_no_event_and_no_new_refresh_rate_is_found_while_shown(
    tmp_path: Path, window: FakeWindow, http, monkeypatch: pytest.MonkeyPatch
):
    """`hyprctl keyword monitor`, or a drag between two monitors of one rate, may post nothing.
    A hidden window asks nothing."""
    monkeypatch.setattr("tidalviz.host.STATS_INTERVAL_S", 0.05)
    async with scaled_hyprland(monkeypatch) as hypr:
        h = await started_host(tmp_path, window, watch_hyprland=True)
        try:
            shell = await connect(h, http)
            await shell.next_json("hello")
            await asyncio.sleep(0.8)  # the first looks and reads are over
            hypr.clients = [hyprland_client(4, **ON_SECOND)]  # no event, still 60 Hz
            async with asyncio.timeout(1.0):
                while (await shell.next_json("display"))["scale"] != 1.5:
                    pass
            h.set_window_visible(False)
            await asyncio.sleep(0.2)
            asked = len(hypr.requests)
            await asyncio.sleep(0.3)
            assert len(hypr.requests) == asked
        finally:
            await h.stop()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="Hyprland is Linux-only")
async def test_a_hung_hyprland_holds_neither_hello_nor_the_stats_tick(
    tmp_path: Path,
    window: FakeWindow,
    http,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """Each read waits `SCALE_WAIT_S` (0.25 s), not the watcher's 2 s a request."""
    monkeypatch.setattr("tidalviz.host.STATS_INTERVAL_S", 0.05)
    caplog.set_level(logging.DEBUG, logger="tidalviz.host")
    async with scaled_hyprland(monkeypatch, GatedHyprland) as hypr:  # never answers
        h = await started_host(tmp_path, window, watch_hyprland=True)
        try:
            async with asyncio.timeout(1.5):
                shell = await connect(h, http)
                assert (await shell.next_json("hello"))["scale"] == 0
            assert "Hyprland did not answer" in caplog.text
            async with asyncio.timeout(1.5):  # unbounded: one tick in 2 s
                for _ in range(3):
                    await shell.next_json("stats")
        finally:
            assert isinstance(hypr, GatedHyprland)
            hypr.gate.set()  # let its handlers finish
            await h.stop()


@pytest.mark.asyncio
async def test_unload_hidden_seconds_is_a_shell_setting_that_persists(host: Host, http):
    shell = await connect(host, http)
    hello = await shell.next_json("hello")
    assert hello["settings"]["unloadHiddenSeconds"] == 300
    await shell.send({"type": "settings", "unloadHiddenSeconds": 0})
    await asyncio.sleep(0.1)
    assert host.settings.data["unloadHiddenSeconds"] == 0
    again = await connect(host, http)
    assert (await again.next_json("hello"))["settings"]["unloadHiddenSeconds"] == 0
