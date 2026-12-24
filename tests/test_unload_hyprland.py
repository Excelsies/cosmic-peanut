"""The last look before the web process is ended: Hyprland is asked again, and anything but a
clear "hidden" keeps the process (see `tests/unload_support.py`)."""

import os
import shutil
import sys
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from tests.test_host import GatedHyprland
from tests.test_hyprland import client as hyprland_client
from tests.test_hyprland_watcher import FakeHyprland
from tests.unload_support import LONG, FakeProcess, Start, settle, shell_of
from tidalviz.host import Host

pytest_plugins = ["tests.unload_support"]

# --- the last look before ending (Hyprland) ----------------------------------------------------

linux = pytest.mark.skipif(sys.platform != "linux", reason="Hyprland is Linux-only")


@pytest_asyncio.fixture
async def watched(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Host, FakeHyprland]]:
    runtime = Path(tempfile.mkdtemp(prefix="xdg"))
    hypr = GatedHyprland(runtime / "hypr" / "sig")
    hypr.gate.set()
    hypr.folder.mkdir(parents=True)
    hypr.clients = [hyprland_client(1, pid=os.getpid())]
    await hypr.start()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "sig")
    monkeypatch.delenv("TIDALVIZ_HYPRLAND_VISIBILITY", raising=False)
    h = await start(watch_hyprland=True)
    await settle()
    yield h, hypr
    hypr.gate.set()
    await h.stop()
    await hypr.close()
    shutil.rmtree(runtime, ignore_errors=True)


async def hide_in_hyprland(hypr: FakeHyprland) -> None:
    hypr.clients = [hyprland_client(21, pid=os.getpid())]
    await hypr.emit("movewindowv2>>0x1,21,21")
    await settle()


@linux
@pytest.mark.asyncio
async def test_hyprland_still_saying_hidden_lets_it_end(
    watched: tuple[Host, FakeHyprland], process: FakeProcess
):
    _, hypr = watched
    await hide_in_hyprland(hypr)
    await settle(LONG)
    assert process.calls == ["end"]
    hypr.clients = [hyprland_client(1, pid=os.getpid())]
    await hypr.emit("workspacev2>>1,1")
    await settle()
    assert process.calls == ["end", "reload"]


@linux
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "clients",
    [[hyprland_client(1, pid=os.getpid())], b"not json", []],
    ids=["visible", "unreadable", "unlisted"],
)
async def test_anything_but_a_clear_hidden_keeps_the_process(
    watched: tuple[Host, FakeHyprland], process: FakeProcess, clients: Any
):
    """The window came back without an event, or Hyprland can't say: unknown is visible."""
    _, hypr = watched
    await hide_in_hyprland(hypr)
    hypr.clients = clients
    await settle(LONG)
    assert process.calls == []


@linux
@pytest.mark.asyncio
async def test_show_while_the_last_look_is_pending_wins(
    watched: tuple[Host, FakeHyprland], process: FakeProcess
):
    h, hypr = watched
    assert isinstance(hypr, GatedHyprland)
    await hide_in_hyprland(hypr)
    hypr.gate.clear()  # the look before ending hangs
    await settle(LONG)
    assert process.calls == []
    h.set_window_visible(True)
    hypr.gate.set()
    await settle(LONG)
    assert process.calls == []


@linux
@pytest.mark.asyncio
async def test_off_while_the_last_look_is_pending_wins(
    watched: tuple[Host, FakeHyprland], process: FakeProcess, http
):
    h, hypr = watched
    assert isinstance(hypr, GatedHyprland)
    shell = await shell_of(h, http, visible=False)
    await hide_in_hyprland(hypr)
    hypr.gate.clear()
    await settle(LONG)
    await shell.send({"type": "settings", "unloadHiddenSeconds": 0})
    await settle()
    hypr.gate.set()
    await settle(LONG)
    assert process.calls == []
