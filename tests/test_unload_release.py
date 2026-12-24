"""After the web process of a hidden window is ended, the host hands its own free heap memory
back to the system: nothing is on screen, so the pause is not seen."""

import pytest

from tests.unload_support import DELAY, LONG, SECOND, FakeProcess, settle, shell_of
from tidalviz import memory
from tidalviz.host import Host

pytest_plugins = ["tests.unload_support"]

AFTER = 0.3  # `RELEASE_AFTER_S` for these tests
ENDED = DELAY * SECOND + 0.1  # ended, and the release still ahead


@pytest.fixture
def trims(monkeypatch: pytest.MonkeyPatch, process: FakeProcess) -> None:
    """The C call is the boundary: it logs itself among the web process's calls."""

    def trim(_pad: int) -> int:
        process.calls.append("trim")
        return 1

    monkeypatch.setattr(memory, "_malloc_trim", lambda: trim)
    monkeypatch.setattr("tidalviz.unload.RELEASE_AFTER_S", AFTER)


@pytest.mark.asyncio
async def test_free_memory_is_released_once_after_the_end(
    trims: None, host: Host, process: FakeProcess
):
    host.set_window_visible(False)
    await settle(ENDED)
    assert process.calls == ["end"]  # not before the process had time to go
    await settle(AFTER + LONG)
    assert process.calls == ["end", "trim"]


@pytest.mark.asyncio
async def test_show_right_after_the_end_is_not_delayed_by_a_release(
    trims: None, host: Host, process: FakeProcess
):
    host.set_window_visible(False)
    await settle(ENDED)
    host.set_window_visible(True)
    await settle(AFTER + LONG)
    assert process.calls == ["end", "reload"]


@pytest.mark.asyncio
async def test_quitting_after_the_end_releases_nothing(
    trims: None, host: Host, process: FakeProcess
):
    host.set_window_visible(False)
    await settle(ENDED)
    await host.stop()
    await settle(AFTER + LONG)
    assert "trim" not in process.calls


@pytest.mark.asyncio
async def test_off_right_after_the_end_keeps_the_release(
    trims: None, host: Host, process: FakeProcess, http
):
    # Off cannot bring back an ended page: the window is still hidden, so the memory still goes.
    host.set_window_visible(False)
    await settle(ENDED)
    shell = await shell_of(host, http, visible=False)
    await shell.send({"type": "settings", "unloadHiddenSeconds": 0})
    await settle(AFTER + LONG)
    assert process.calls == ["end", "trim"]
