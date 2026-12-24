"""`app.create_host`: what joins the window to the host's unloading. The host, the window object and
the sockets are real; only the two calls into GTK's web view are recorded (`test_window_gtk.py`
drives those)."""

import asyncio
import logging
import os
import shutil
import sys
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio

from tests.test_host import BUILTINS, connect
from tests.test_hyprland import client as hyprland_client
from tests.test_hyprland_watcher import FakeHyprland
from tests.unload_support import LONG, settle
from tidalviz.app import create_host
from tidalviz.host import Host

pytest_plugins = ["tests.unload_support"]

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the GTK window")


@pytest_asyncio.fixture
async def hypr(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FakeHyprland]:
    """Never the session's own Hyprland."""
    runtime = Path(tempfile.mkdtemp(prefix="xdg"))
    fake = FakeHyprland(runtime / "hypr" / "sig")
    fake.folder.mkdir(parents=True)
    fake.clients = [hyprland_client(1, pid=os.getpid())]
    await fake.start()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "sig")
    monkeypatch.delenv("TIDALVIZ_HYPRLAND_VISIBILITY", raising=False)
    yield fake
    await fake.close()
    shutil.rmtree(runtime, ignore_errors=True)


@pytest_asyncio.fixture
async def wired(
    tmp_path: Path, hypr: FakeHyprland
) -> AsyncIterator[tuple[Host, object, list[str]]]:
    from tidalviz.window_gtk import GtkWindow

    calls: list[str] = []
    window = GtkWindow()
    window.end_web_process = lambda: calls.append("end")
    window.reload_page = lambda: calls.append("reload")
    host = create_host(
        window,
        asyncio.get_running_loop(),
        root=tmp_path / "home",
        builtin_dirs=BUILTINS,
        source_id="synthetic:demo",
    )
    host.settings.update({"unloadHiddenSeconds": 10})
    await host.start()
    await settle()
    yield host, window, calls
    await host.stop()


@pytest.mark.asyncio
async def test_minimizing_the_window_ends_and_restoring_reloads(
    wired: tuple[Host, object, list[str]],
):
    _, window, calls = wired
    window.on_minimized(True)  # type: ignore[attr-defined]
    await settle(LONG)
    assert calls == ["end"]
    window.on_minimized(False)  # type: ignore[attr-defined]
    await settle()
    assert calls == ["end", "reload"]


@pytest.mark.asyncio
async def test_a_hyprland_hide_ends_the_web_process(
    wired: tuple[Host, object, list[str]], hypr: FakeHyprland
):
    _, _, calls = wired
    hypr.clients = [hyprland_client(21, pid=os.getpid())]
    await hypr.emit("movewindowv2>>0x1,21,21")
    await settle(LONG)
    assert calls == ["end"]


def attached(window: Any) -> Any:
    """`window` joined to a pywebview window that is never shown; the events are pywebview's own."""
    from webview.event import Event  # type: ignore[import-untyped]

    events = SimpleNamespace(before_show=Event(None, True), closing=Event(None, True))
    window.attach(SimpleNamespace(events=events), borderless=False)
    return events


async def close(window_events: Any, hypr: FakeHyprland) -> None:
    """As pywebview closes: `closing`, then the window goes and Hyprland no longer lists it."""
    assert window_events.closing.set() is False  # nothing of ours refuses the close
    hypr.clients = []
    await hypr.emit("closewindow>>0x1")
    await settle(LONG)


@pytest.mark.asyncio
async def test_closing_an_ended_window_reloads_nothing(
    wired: tuple[Host, object, list[str]], hypr: FakeHyprland, caplog: pytest.LogCaptureFixture
):
    _, window, calls = wired
    events = attached(window)
    hypr.clients = [hyprland_client(21, pid=os.getpid())]
    await hypr.emit("movewindowv2>>0x1,21,21")
    await settle(LONG)
    assert calls == ["end"]
    with caplog.at_level(logging.INFO):
        await close(events, hypr)
    assert "window on screen" in caplog.text  # unknown still reads as visible
    assert calls == ["end"]


@pytest.mark.asyncio
async def test_closing_during_the_countdown_ends_nothing(
    wired: tuple[Host, object, list[str]], hypr: FakeHyprland
):
    _, window, calls = wired
    events = attached(window)
    window.on_minimized(True)  # type: ignore[attr-defined]
    await settle()
    events.closing.set()
    await settle(LONG)
    assert calls == []


@pytest.mark.asyncio
async def test_elsewhere_the_shell_does_the_unloading(
    tmp_path: Path, http, monkeypatch: pytest.MonkeyPatch
):
    with monkeypatch.context() as m:
        m.setattr(sys, "platform", "darwin")
        host = create_host(
            object(),
            asyncio.get_running_loop(),
            root=tmp_path / "home",
            builtin_dirs=BUILTINS,
            source_id="synthetic:demo",
        )
    await host.start()
    try:
        hello = await (await connect(host, http)).next_json("hello")
        assert hello["hostUnloads"] is False
    finally:
        await host.stop()
