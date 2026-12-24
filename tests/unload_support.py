"""Shared by the `test_unload_*` files: the fake web process and a host that uses it.

The web process itself is the one boundary faked (`WebProcess`, GTK in the app). Settings times
are scaled down: one "second" of the setting lasts `SECOND` here.

PYTEST_DONT_REWRITE: helpers and fixtures only, imported before pytest loads it as a plugin.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import aiohttp
import pytest
import pytest_asyncio

from tests.test_host import BUILTINS, FakeWindow, Shell, connect
from tidalviz.host import Host

SECOND = 0.02
DELAY = 10  # the setting, in (scaled) seconds: 0.2 s of test time
LONG = DELAY * SECOND * 2.5  # well past the delay
SHORT = DELAY * SECOND * 0.4  # well short of it


class FakeProcess:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def end_web_process(self) -> None:
        self.calls.append("end")

    def reload_page(self) -> None:
        self.calls.append("reload")


@pytest.fixture(autouse=True)
def fast_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tidalviz.unload.SECOND_S", SECOND)


@pytest.fixture
def process() -> FakeProcess:
    return FakeProcess()


@pytest.fixture
def window() -> FakeWindow:
    return FakeWindow()


@pytest_asyncio.fixture
async def http() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as s:
        yield s


Start = Callable[..., Any]


@pytest_asyncio.fixture
async def start(tmp_path: Path, window: FakeWindow, process: FakeProcess) -> AsyncIterator[Start]:
    made: list[Host] = []

    async def make(*, delay: int = DELAY, **options: Any) -> Host:
        options.setdefault("web_process", process)
        h = Host(
            root=tmp_path / "home",
            builtin_dirs=BUILTINS,
            source_id="synthetic:demo",
            window=window,
            **options,
        )
        h.settings.update({"unloadHiddenSeconds": delay})
        await h.start()
        made.append(h)
        return h

    yield make
    for h in made:
        await h.stop()


@pytest_asyncio.fixture
async def host(start: Start) -> Host:
    return await start()


async def shell_of(h: Host, http: aiohttp.ClientSession, *, visible: bool = True) -> Shell:
    """A shell as the page behaves: greeted, then stating its visibility."""
    shell = await connect(h, http)
    await shell.next_json("hello")
    await shell.send({"type": "visibility", "visible": visible})
    return shell


async def settle(seconds: float = 0.05) -> None:
    await asyncio.sleep(seconds)
