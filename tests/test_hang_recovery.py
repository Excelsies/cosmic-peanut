"""Hang recovery: restart the visualizer that stopped responding, disable it only if it freezes
again soon after, and never reload for ever (docs/protocols.md §4 "Hang recovery").

One injected clock drives the control channel's watchdog and the host's 60 s, and the tests call
the watchdog check themselves, so nothing here depends on how long anything takes.
"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiohttp
import pytest
import pytest_asyncio

from tests.test_host import BUILTINS, FakeWindow, Shell, connect
from tidalviz.host import Host
from tidalviz.plugins import PluginRegistry
from tidalviz.transport.control import HANG_AFTER_S

BARS, ORBIT, UNDERTOW = "builtin/bars", "builtin/orbit", "builtin/undertow"
PULSAR, STARGATE = "builtin/pulsar", "builtin/stargate"
RESTARTED = {
    "type": "status",
    "level": "warn",
    "text": "The visualizer stopped responding, so Tidalviz restarted it.",
}
DISABLED_REASON = "It froze the window, so Tidalviz reloaded without it."


def disabled_notice(key: str) -> dict[str, Any]:
    return {"type": "disabled", "key": key, "reason": DISABLED_REASON}


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Rig:
    """A host on a fake clock, and one shell after another that stops responding."""

    def __init__(
        self, host: Host, window: FakeWindow, clock: FakeClock, http: aiohttp.ClientSession
    ) -> None:
        self.host, self.window, self.clock = host, window, clock
        self._http = http
        self._shell: Shell | None = None
        self.hung_at = clock.now  # when the last silent page was looked at

    @property
    def recoveries(self) -> int:
        return self.window.calls.count("recover")

    @property
    def shell(self) -> Shell:
        assert self._shell is not None
        return self._shell

    async def load(self) -> list[dict[str, Any]]:
        """The (re)loaded page connects. Returns the notices the host kept for it."""
        if self._shell is not None:
            await self._shell.ws.close()
        self._shell = await connect(self.host, self._http)
        await self._shell.next_json("hello")
        await self._shell.next_json("windowVisibility")
        # The notices follow at once. The reply to a request sent now comes after all of them.
        await self.shell.send({"type": "enable", "key": "test/end-of-notices"})
        notices: list[dict[str, Any]] = []
        async with asyncio.timeout(5):
            while True:
                frame = await self.shell.ws.receive()
                if frame.type == aiohttp.WSMsgType.BINARY:  # analysis frames
                    continue
                assert frame.type == aiohttp.WSMsgType.TEXT, f"socket closed: {frame.type}"
                msg = frame.json()
                if msg["type"] == "visualizers":
                    break
                if msg["type"] in ("status", "disabled"):
                    notices.append(msg)
        return notices

    async def select(self, key: str) -> None:
        await self.shell.send({"type": "select", "key": key})
        async with asyncio.timeout(5):
            while self.host.settings.data["active"] != key:
                await asyncio.sleep(0)

    def freeze(self, *, since_last: float | None = None) -> None:
        """The connected page goes silent until the watchdog looks: `HANG_AFTER_S` from now, or
        `since_last` seconds after the previous hang."""
        if since_last is None:
            self.clock.now += HANG_AFTER_S
        else:
            assert self.hung_at + since_last >= self.clock.now + HANG_AFTER_S
            self.clock.now = self.hung_at + since_last
        self.hung_at = self.clock.now
        self.host.servers.control.check_watchdog()

    async def hang(
        self, key: str | None = None, *, since_last: float | None = None
    ) -> list[dict[str, Any]]:
        """A page loads, shows `key` (None: reports nothing) and freezes."""
        notices = await self.load()
        if key is not None:
            await self.select(key)
        self.freeze(since_last=since_last)
        return notices

    def disabled(self) -> set[str]:
        return {v["key"] for v in self.host.visualizers() if v["disabled"]}

    def saved_disabled(self) -> set[str]:
        saved = PluginRegistry(self.host.settings.path.parent, BUILTINS)
        return {v["key"] for v in saved.visualizers() if v["disabled"]}


@pytest_asyncio.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    window, clock = FakeWindow(), FakeClock()
    host = Host(
        root=tmp_path / "home",
        builtin_dirs=BUILTINS,
        source_id="synthetic:demo",
        window=window,
        clock=clock,
    )
    await host.start()
    async with aiohttp.ClientSession() as http:
        yield Rig(host, window, clock, http)
    await host.stop()


@pytest.mark.asyncio
async def test_a_first_hang_restarts_the_same_visualizer_and_says_so(rig: Rig):
    await rig.hang(BARS)
    assert rig.recoveries == 1
    assert rig.disabled() == set() and rig.saved_disabled() == set()
    assert rig.host.settings.data["active"] == BARS
    assert await rig.load() == [RESTARTED]


@pytest.mark.asyncio
@pytest.mark.parametrize("since_last", [HANG_AFTER_S, 60.0])
async def test_a_second_hang_within_a_minute_disables_it(rig: Rig, since_last: float):
    await rig.hang(BARS)
    assert await rig.hang(since_last=since_last) == [RESTARTED]
    assert rig.recoveries == 2
    assert rig.disabled() == {BARS} and rig.saved_disabled() == {BARS}
    assert await rig.load() == [disabled_notice(BARS)]


@pytest.mark.asyncio
async def test_a_hang_more_than_a_minute_later_is_a_first_hang_again(rig: Rig):
    await rig.hang(BARS)
    for n in (2, 3, 4, 5, 6):
        await rig.hang(BARS, since_last=60.001)
        assert rig.recoveries == n
    assert rig.disabled() == set() and rig.saved_disabled() == set()
    assert await rig.load() == [RESTARTED]


@pytest.mark.asyncio
async def test_a_hang_of_another_visualizer_in_between_does_not_hide_a_second_one(rig: Rig):
    await rig.hang(BARS)
    await rig.hang(ORBIT)
    await rig.hang(BARS)
    assert rig.recoveries == 3 and rig.disabled() == {BARS}
    assert await rig.load() == [disabled_notice(BARS)]


@pytest.mark.asyncio
async def test_two_that_take_turns_freezing_are_both_disabled(rig: Rig):
    for key in (BARS, ORBIT, BARS, ORBIT):
        await rig.hang(key, since_last=20.0)
    assert rig.recoveries == 4
    assert rig.disabled() == {BARS, ORBIT} and rig.saved_disabled() == {BARS, ORBIT}


@pytest.mark.asyncio
async def test_five_visualizers_hanging_one_after_another_are_each_restarted(rig: Rig):
    for n, key in enumerate((BARS, ORBIT, UNDERTOW, PULSAR, STARGATE), start=1):
        await rig.hang(key)
        assert rig.recoveries == n
        assert await rig.load() == [RESTARTED]
    assert rig.disabled() == set() and rig.saved_disabled() == set()


@pytest.mark.asyncio
async def test_two_broken_ones_in_a_row_are_both_disabled(rig: Rig):
    for key in (BARS, BARS, ORBIT, ORBIT):
        await rig.hang(key)
    assert rig.recoveries == 4 and rig.disabled() == {BARS, ORBIT}
    assert await rig.load() == [disabled_notice(ORBIT)]


@pytest.mark.asyncio
async def test_a_page_that_freezes_before_reporting_its_new_selection_cannot_loop(rig: Rig):
    await rig.hang(BARS)
    await rig.hang(BARS)  # disabled, and `active` still names it
    await rig.hang()
    assert rig.host.settings.data["active"] == BARS
    assert rig.recoveries == 3  # the one reload a minute that needs nothing to disable
    for _ in range(5):
        assert await rig.hang() == []
    assert rig.recoveries == 3
    await rig.hang(since_last=60.001)
    assert rig.recoveries == 4 and rig.disabled() == {BARS}
    assert await rig.load() == []  # nothing was restarted or disabled, so nothing to say


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [None, "gone/visualizer"])
async def test_with_nothing_to_disable_there_is_one_reload_a_minute(rig: Rig, key: str | None):
    await rig.hang(key)
    assert rig.recoveries == 1
    await rig.hang(since_last=60.0)  # still within
    assert rig.recoveries == 1
    await rig.hang(since_last=2.0)  # 62 s after the reload: a refusal does not extend the wait
    assert rig.recoveries == 2
    await rig.hang(since_last=60.001)
    assert rig.recoveries == 3
    assert rig.disabled() == set() and await rig.load() == []


@pytest.mark.asyncio
async def test_enabling_it_again_forgets_its_hang(rig: Rig):
    await rig.hang(BARS)
    await rig.hang(BARS)
    await rig.load()
    await rig.shell.send({"type": "enable", "key": BARS})
    await rig.shell.next_json("visualizers")
    await rig.hang(BARS)
    assert rig.recoveries == 3 and rig.disabled() == set() and rig.saved_disabled() == set()
    assert await rig.load() == [RESTARTED]


@pytest.mark.asyncio
async def test_a_notice_is_delivered_once(rig: Rig):
    await rig.hang(BARS)
    assert await rig.load() == [RESTARTED]
    assert await rig.load() == []
    assert await rig.load() == []


@pytest.mark.asyncio
async def test_a_page_that_goes_silent_while_the_window_closes_is_no_hang(rig: Rig):
    await rig.load()
    await rig.select(BARS)
    rig.host.window_closing()
    rig.freeze()
    assert rig.recoveries == 0 and rig.disabled() == set()


@pytest.mark.asyncio
async def test_a_hidden_page_that_goes_silent_is_no_hang(rig: Rig):
    await rig.load()
    await rig.shell.send({"type": "visibility", "visible": False})
    await rig.select(BARS)  # handled after the visibility sent before it
    rig.freeze()
    assert rig.recoveries == 0 and rig.disabled() == set()
