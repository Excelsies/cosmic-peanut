"""The last look before the web process is ended is tried again 5, 15 and 45 s apart
(docs/protocols.md). `HiddenUnload` with its real numbers, on a loop clock the test moves."""

import asyncio

import pytest

from tests.unload_support import FakeProcess
from tidalviz.unload import HiddenUnload


class Clock:
    """The loop's time, plus what the test has skipped."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._skipped = 0.0
        loop = asyncio.get_running_loop()
        real = loop.time
        monkeypatch.setattr(loop, "time", lambda: real() + self._skipped)

    async def skip(self, seconds: float) -> None:
        self._skipped += seconds
        for _ in range(10):  # loop turns: the due timer, then the task it wakes
            await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_the_last_look_is_tried_again_5_15_and_45_s_apart_and_then_left(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr("tidalviz.unload.SECOND_S", 1.0)  # other unload tests scale it down
    clock = Clock(monkeypatch)
    looks = 0

    async def not_confirmed() -> bool:
        nonlocal looks
        looks += 1
        return False

    process = FakeProcess()
    unload = HiddenUnload(
        process,
        seconds=lambda: 1,
        blocked=lambda: False,
        confirm_hidden=not_confirmed,
        before_end=lambda: None,
    )
    unload.set_hidden(True)
    await clock.skip(1.5)
    assert looks == 1
    for retry, wait in enumerate((5, 15, 45), start=1):
        await clock.skip(wait - 0.5)
        assert looks == retry, f"looked again before {wait} s had passed"
        await clock.skip(1)
        assert looks == retry + 1, f"no look {wait} s after the one before"
    await clock.skip(1000)
    assert looks == 4
    assert process.calls == []
    unload.close()
