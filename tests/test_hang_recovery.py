"""Hang recovery: restart the visualizer that stopped responding, disable it only if it freezes
again soon after, and never reload for ever (docs/protocols.md §4 `heartbeat`).

The host's clock is injected, so no test waits out the 60 s. The hangs themselves are real: a
shell that sends no heartbeat, seen by the watchdog after a shortened `hang_after`.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from pathlib import Path

import aiohttp
import pytest
import pytest_asyncio

from tests.test_host import BUILTINS, FakeWindow, Shell, connect
from tidalviz.host import Host
from tidalviz.plugins import PluginRegistry

HANG_AFTER = 0.3
BARS, ORBIT, UNDERTOW = "builtin/bars", "builtin/orbit", "builtin/undertow"
RESTARTED = {
    "type": "status",
    "level": "warn",
    "text": "The visualizer stopped responding, so Tidalviz restarted it.",
}
DISABLED_REASON = "It froze the window, so Tidalviz reloaded without it."


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Rig:
    """A host with an injected clock, and one shell after another that stops responding."""

    def __init__(
        self,
        host: Host,
        window: FakeWindow,
        clock: FakeClock,
        http: aiohttp.ClientSession,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self.host, self.window, self.clock = host, window, clock
        self._http, self._caplog = http, caplog
        self._shell: Shell | None = None

    @property
    def recoveries(self) -> int:
        return self.window.calls.count("recover")

    async def load(self) -> Shell:
        """The (re)loaded page connects and is greeted."""
        if self._shell is not None:
            await self._shell.ws.close()
        self._shell = await connect(self.host, self._http)
        await self._shell.next_json("hello")
        await self._shell.next_json("windowVisibility")
        return self._shell

    async def freeze(self, key: str | None = None) -> None:
        """The connected page shows `key` and goes silent until the watchdog has acted."""
        assert self._shell is not None
        seen = self._hangs()
        if key is not None:
            await self._shell.send({"type": "select", "key": key})
        async with asyncio.timeout(5):
            while self._hangs() == seen:
                await asyncio.sleep(0.02)

    async def hang(self, key: str | None = None) -> None:
        await self.load()
        await self.freeze(key)

    def disabled(self) -> set[str]:
        return {v["key"] for v in self.host.visualizers() if v["disabled"]}

    def saved_disabled(self) -> set[str]:
        saved = PluginRegistry(self.host.settings.path.parent, BUILTINS)
        return {v["key"] for v in saved.visualizers() if v["disabled"]}

    def _hangs(self) -> int:
        return sum("no heartbeat" in r.getMessage() for r in self._caplog.records)


@pytest_asyncio.fixture
async def rig(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> AsyncIterator[Rig]:
    caplog.set_level(logging.WARNING)
    window, clock = FakeWindow(), FakeClock()
    host = Host(
        root=tmp_path / "home",
        builtin_dirs=BUILTINS,
        source_id="synthetic:demo",
        window=window,
        hang_after=HANG_AFTER,
        clock=clock,
    )
    await host.start()
    async with aiohttp.ClientSession() as http:
        yield Rig(host, window, clock, http, caplog)
    await host.stop()


@pytest.mark.asyncio
async def test_a_first_hang_restarts_the_same_visualizer_and_says_so(rig: Rig):
    await rig.hang(BARS)
    assert rig.recoveries == 1
    assert rig.disabled() == set() and rig.saved_disabled() == set()
    assert rig.host.settings.data["active"] == BARS
    shell = await rig.load()
    assert await shell.next_json("status") == RESTARTED


@pytest.mark.asyncio
@pytest.mark.parametrize("later", [1.0, 60.0])
async def test_a_second_hang_within_a_minute_disables_it(rig: Rig, later: float):
    await rig.hang(BARS)
    shell = await rig.load()
    await shell.next_json("status")
    rig.clock.now += later
    await rig.freeze()  # the reloaded page shows bars again and freezes
    assert rig.recoveries == 2
    assert rig.disabled() == {BARS} and rig.saved_disabled() == {BARS}
    shell = await rig.load()
    assert await shell.next_json("disabled") == {
        "type": "disabled",
        "key": BARS,
        "reason": DISABLED_REASON,
    }


@pytest.mark.asyncio
async def test_a_hang_more_than_a_minute_later_is_a_first_hang_again(rig: Rig):
    await rig.hang(BARS)
    for n in (2, 3, 4, 5, 6):
        rig.clock.now += 60.001
        await rig.hang(BARS)
        assert rig.recoveries == n
    assert rig.disabled() == set() and rig.saved_disabled() == set()
    shell = await rig.load()
    assert await shell.next_json("status") == RESTARTED


@pytest.mark.asyncio
async def test_another_visualizer_hanging_soon_after_gets_its_own_first_hang(rig: Rig):
    await rig.hang(BARS)
    rig.clock.now += 10
    await rig.hang(ORBIT)  # the user or auto-cycle switched
    assert rig.recoveries == 2 and rig.disabled() == set()
    rig.clock.now += 10
    await rig.hang(ORBIT)
    assert rig.recoveries == 3 and rig.disabled() == {ORBIT}


@pytest.mark.asyncio
async def test_reloads_close_together_stop_at_four(rig: Rig):
    await rig.hang(BARS)
    await rig.hang(BARS)  # disabled
    await rig.hang(ORBIT)
    await rig.hang(ORBIT)  # disabled
    assert rig.recoveries == 4 and rig.disabled() == {BARS, ORBIT}
    rig.clock.now += 30
    await rig.hang(UNDERTOW)
    assert rig.recoveries == 4 and rig.disabled() == {BARS, ORBIT}
    rig.clock.now += 30.001  # a minute after the last reload: counting starts over
    await rig.hang(UNDERTOW)
    assert rig.recoveries == 5 and rig.disabled() == {BARS, ORBIT}


@pytest.mark.asyncio
async def test_hangs_that_alternate_between_visualizers_do_not_reload_for_ever(rig: Rig):
    for i in range(7):
        rig.clock.now += 20  # the chain stays unbroken: each well within a minute of the last
        await rig.hang((BARS, ORBIT)[i % 2])
    assert rig.recoveries == 4 and rig.disabled() == set()


@pytest.mark.asyncio
async def test_with_no_active_visualizer_there_is_one_reload_a_minute(rig: Rig):
    await rig.hang()
    for _ in range(3):
        rig.clock.now += 1
        await rig.hang()
    assert rig.recoveries == 1 and rig.disabled() == set()
    rig.clock.now += 60
    await rig.hang()
    assert rig.recoveries == 2


@pytest.mark.asyncio
async def test_a_page_that_goes_silent_while_the_window_closes_is_no_hang(rig: Rig):
    shell = await rig.load()
    await shell.send({"type": "select", "key": BARS})
    rig.host.window_closing()
    await rig.freeze()
    assert rig.recoveries == 0 and rig.disabled() == set()
