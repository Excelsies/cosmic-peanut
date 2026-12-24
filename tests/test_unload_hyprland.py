"""The last look before the web process is ended: Hyprland is asked again, and anything but a
clear "hidden" keeps the process (see `tests/unload_support.py`)."""

import asyncio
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
from tests.unload_support import LONG, SECOND, FakeProcess, Start, settle, shell_of
from tidalviz.host import Host

pytest_plugins = ["tests.unload_support"]

# --- the last look before ending (Hyprland) ----------------------------------------------------


class FlakyHyprland(GatedHyprland):
    """Hangs up without a reply on the next `failures` requests."""

    failures = 0

    async def _request(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        if not self.failures:
            return await super()._request(r, w)
        self.failures -= 1
        await r.read(1024)
        w.close()


linux = pytest.mark.skipif(sys.platform != "linux", reason="Hyprland is Linux-only")


@pytest_asyncio.fixture
async def watched(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Host, FakeHyprland]]:
    runtime = Path(tempfile.mkdtemp(prefix="xdg"))
    hypr = FlakyHyprland(runtime / "hypr" / "sig")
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


UNSPELLABLE = {"id": 0, "name": "?"}


@linux
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("clients", "monitors"),
    [
        ([{**hyprland_client(21, pid=os.getpid()), "workspace": UNSPELLABLE}], None),
        (None, [{"id": 0, "activeWorkspace": UNSPELLABLE}]),
    ],
    ids=["our-workspace", "every-monitor"],
)
async def test_a_reply_that_names_no_workspace_keeps_the_process(
    watched: tuple[Host, FakeHyprland], process: FakeProcess, clients: Any, monitors: Any
):
    _, hypr = watched
    await hide_in_hyprland(hypr)
    hypr.clients = clients or hypr.clients
    hypr.monitors = monitors or hypr.monitors
    await settle(LONG)
    assert process.calls == []


@linux
@pytest.mark.asyncio
async def test_a_minimized_window_needs_no_word_from_hyprland(
    watched: tuple[Host, FakeHyprland], process: FakeProcess
):
    h, _ = watched  # Hyprland goes on listing the window on a shown workspace
    h.set_window_minimized(True)
    await settle(LONG)
    assert process.calls == ["end"]


# --- a last look that fails is tried again, a few times ----------------------------------------

LOOKS = 4  # the first and three more, 5, 15 and 45 (scaled) seconds apart
ALL_TRIES = SECOND * (10 + 5 + 15 + 45) + 0.3


@linux
@pytest.mark.asyncio
async def test_a_failed_last_look_is_tried_again(
    watched: tuple[Host, FakeHyprland], process: FakeProcess
):
    _, hypr = watched
    assert isinstance(hypr, FlakyHyprland)
    await hide_in_hyprland(hypr)
    hypr.failures = 1
    await settle(LONG)
    assert hypr.failures == 0 and process.calls == ["end"]


@linux
@pytest.mark.asyncio
async def test_the_tries_are_bounded_and_the_next_hide_has_them_again(
    watched: tuple[Host, FakeHyprland], process: FakeProcess
):
    h, hypr = watched
    assert isinstance(hypr, FlakyHyprland)
    await hide_in_hyprland(hypr)
    hypr.failures = 100
    await settle(ALL_TRIES)
    assert 100 - hypr.failures == LOOKS and process.calls == []
    await settle(SECOND * 60)
    assert 100 - hypr.failures == LOOKS
    h.set_window_visible(True)
    h.set_window_visible(False)
    hypr.failures = 0
    await settle(LONG)
    assert process.calls == ["end"]


@linux
@pytest.mark.asyncio
@pytest.mark.parametrize("by", ["show", "off", "quit"])
async def test_show_off_and_quit_stop_the_tries(
    watched: tuple[Host, FakeHyprland], process: FakeProcess, http, by: str
):
    h, hypr = watched
    assert isinstance(hypr, FlakyHyprland)
    # a connected shell has its monitor polled, which asks Hyprland too
    shell = await shell_of(h, http, visible=False) if by == "off" else None
    await hide_in_hyprland(hypr)
    hypr.failures = 100
    await settle(SECOND * 10)  # past the first look
    assert hypr.failures < 100
    if by == "show":
        h.set_window_visible(True)
    elif shell is not None:
        await shell.send({"type": "settings", "unloadHiddenSeconds": 0})
    else:
        await h.stop()
    await settle()
    left = hypr.failures
    await settle(ALL_TRIES)
    assert hypr.failures == left and process.calls == []
