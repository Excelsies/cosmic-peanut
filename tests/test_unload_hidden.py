"""Linux: the host ends the web process of a window hidden too long, and reloads it on show:
the countdown, the setting, and when not to (see `tests/unload_support.py`)."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from tests.unload_support import (
    DELAY,
    LONG,
    SECOND,
    SHORT,
    FakeProcess,
    Start,
    settle,
    shell_of,
)
from tidalviz.host import Host
from tidalviz.plugins.registry import PendingInstall
from tidalviz.plugins.repo_url import parse_repo_url

pytest_plugins = ["tests.unload_support"]


# --- the countdown ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hidden_long_enough_ends_the_web_process_once(host: Host, process: FakeProcess):
    host.set_window_visible(False)
    await settle(SHORT)
    assert process.calls == []
    await settle(LONG)
    assert process.calls == ["end"]
    await settle(LONG)
    assert process.calls == ["end"]


@pytest.mark.asyncio
async def test_show_before_the_time_is_up_cancels(host: Host, process: FakeProcess):
    host.set_window_visible(False)
    await settle(SHORT)
    host.set_window_visible(True)
    await settle(LONG)
    assert process.calls == []


@pytest.mark.asyncio
async def test_short_hides_do_not_add_up(host: Host, process: FakeProcess):
    for _ in range(5):
        host.set_window_visible(False)
        await settle(SHORT)
        host.set_window_visible(True)
    assert process.calls == []


@pytest.mark.asyncio
async def test_show_after_the_end_reloads_exactly_once(host: Host, process: FakeProcess):
    host.set_window_visible(False)
    await settle(LONG)
    for _ in range(3):
        host.set_window_visible(True)
        host.set_window_minimized(False)
    await settle(LONG)
    assert process.calls == ["end", "reload"]


@pytest.mark.asyncio
async def test_show_in_the_same_turn_as_the_end_still_reloads_after_it(
    host: Host, process: FakeProcess
):
    end = process.end_web_process

    def end_then_show() -> None:
        end()
        asyncio.get_running_loop().call_soon(host.set_window_visible, True)

    process.end_web_process = end_then_show  # type: ignore[method-assign]
    host.set_window_visible(False)
    await settle(LONG)
    assert process.calls == ["end", "reload"]


@pytest.mark.asyncio
async def test_hide_again_during_the_reload_counts_from_the_start(host: Host, process: FakeProcess):
    host.set_window_visible(False)
    await settle(LONG)
    host.set_window_visible(True)  # reloading: no shell yet
    host.set_window_visible(False)
    await settle(SHORT)
    assert process.calls == ["end", "reload"]
    await settle(LONG)
    assert process.calls == ["end", "reload", "end"]
    host.set_window_visible(True)
    assert process.calls == ["end", "reload", "end", "reload"]


@pytest.mark.asyncio
async def test_many_hide_show_cycles_end_and_reload_in_pairs(
    start: Start, process: FakeProcess, http
):
    h = await start(delay=1)
    for _ in range(20):
        shell = await shell_of(h, http)
        h.set_window_visible(False)
        await settle(SECOND * 3)
        h.set_window_visible(True)
        await shell.ws.close()
    assert process.calls == ["end", "reload"] * 20


@pytest.mark.asyncio
async def test_a_second_hide_signal_does_not_restart_the_countdown(
    start: Start, process: FakeProcess
):
    h = await start(delay=50)  # 1 s here
    h.set_window_visible(False)
    await settle(SECOND * 30)
    h.set_window_minimized(True)
    await settle(SECOND * 35)  # 65 since the first signal, 35 since the second
    assert process.calls == ["end"]


# --- the setting ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_shorter_time_already_past_applies_at_once(
    start: Start, process: FakeProcess, http
):
    h = await start(delay=1000)
    shell = await shell_of(h, http, visible=False)
    h.set_window_visible(False)
    await settle(SHORT)
    await shell.send({"type": "settings", "unloadHiddenSeconds": 1})
    await settle()
    assert process.calls == ["end"]


@pytest.mark.asyncio
async def test_a_longer_time_applies_at_once(host: Host, process: FakeProcess, http):
    shell = await shell_of(host, http, visible=False)
    host.set_window_visible(False)
    await shell.send({"type": "settings", "unloadHiddenSeconds": 1000})
    await settle(LONG)
    assert process.calls == []


@pytest.mark.asyncio
async def test_off_while_hidden_cancels_and_on_again_counts_from_the_hide(
    host: Host, process: FakeProcess, http
):
    shell = await shell_of(host, http, visible=False)
    host.set_window_visible(False)
    await shell.send({"type": "settings", "unloadHiddenSeconds": 0})
    await settle(LONG)
    assert process.calls == []
    await shell.send({"type": "settings", "unloadHiddenSeconds": DELAY})
    await settle()
    assert process.calls == ["end"]


@pytest.mark.asyncio
async def test_off_from_the_start_never_ends(start: Start, process: FakeProcess):
    h = await start(delay=0)
    h.set_window_visible(False)
    await settle(LONG)
    assert process.calls == []


@pytest.mark.asyncio
async def test_a_changed_setting_does_nothing_once_ended(host: Host, process: FakeProcess, http):
    host.set_window_visible(False)
    await settle(LONG)
    other = await shell_of(host, http, visible=False)  # any control client
    for seconds in (0, 1, 1000):
        await other.send({"type": "settings", "unloadHiddenSeconds": seconds})
        await settle()  # each alone: a time already past would be due at once
    await settle(LONG)
    assert process.calls == ["end"]
    host.set_window_visible(True)
    assert process.calls == ["end", "reload"]


# --- when not to ----------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{"dev": True}, {"bench_key": "builtin/bars"}])
async def test_dev_and_benchmark_runs_keep_the_process(
    start: Start, process: FakeProcess, options: dict[str, Any]
):
    h = await start(**options)
    h.set_window_visible(False)
    await settle(LONG)
    assert process.calls == []


def fake_install(monkeypatch: pytest.MonkeyPatch, h: Host, gate: asyncio.Event | None = None):
    """The registry's fetch and confirm are network and git; the prompt is what matters here."""
    loop = asyncio.get_running_loop()

    def prepare(url: str) -> PendingInstall:
        if gate is not None:
            asyncio.run_coroutine_threadsafe(gate.wait(), loop).result(5)
        if url == "bad":
            raise ValueError("no such repository")
        return PendingInstall(
            id="p1",
            spec=parse_repo_url(url),
            commit="abc",
            message="",
            visualizers=[],
            temp_dir=Path("unused"),
        )

    monkeypatch.setattr(h.registry, "prepare_install", prepare)
    monkeypatch.setattr(h.registry, "cancel_install", lambda _id: None)


@pytest.mark.asyncio
async def test_an_open_install_prompt_keeps_the_process_until_answered(
    host: Host, process: FakeProcess, http, monkeypatch: pytest.MonkeyPatch
):
    fake_install(monkeypatch, host)
    shell = await shell_of(host, http)
    await shell.send({"type": "install", "url": "owner/repo"})
    await shell.next_json("installPrompt")
    host.set_window_visible(False)
    await settle(LONG)
    assert process.calls == []
    await shell.send({"type": "installConfirm", "id": "p1", "accept": False})
    await settle()
    assert process.calls == ["end"]  # hidden longer than the setting already


@pytest.mark.asyncio
async def test_an_install_still_fetching_keeps_the_process_and_a_failed_one_releases_it(
    host: Host, process: FakeProcess, http, monkeypatch: pytest.MonkeyPatch
):
    gate = asyncio.Event()
    fake_install(monkeypatch, host, gate)
    shell = await shell_of(host, http)
    await shell.send({"type": "install", "url": "bad"})
    await settle()
    host.set_window_visible(False)
    await settle(LONG)
    assert process.calls == []
    gate.set()
    await shell.next_json("installResult")
    await settle()
    assert process.calls == ["end"]


@pytest.mark.asyncio
async def test_a_fetch_started_during_the_countdown_keeps_the_process(
    start: Start, process: FakeProcess, http, monkeypatch: pytest.MonkeyPatch
):
    h = await start(delay=50)  # 1 s here: the fetch starts well inside it
    gate = asyncio.Event()
    fake_install(monkeypatch, h, gate)
    shell = await shell_of(h, http)
    h.set_window_visible(False)
    await shell.send({"type": "install", "url": "bad"})
    try:
        await settle(SECOND * 75)
        assert process.calls == []
    finally:
        gate.set()  # or the fetch thread holds the teardown
    await shell.next_json("installResult")
    await settle()
    assert process.calls == ["end"]


@pytest.mark.asyncio
async def test_a_prompt_lost_while_hidden_lets_the_countdown_go_ahead(
    host: Host, process: FakeProcess, http, monkeypatch: pytest.MonkeyPatch
):
    fake_install(monkeypatch, host)
    shell = await shell_of(host, http)
    await shell.send({"type": "install", "url": "owner/repo"})
    await shell.next_json("installPrompt")
    host.set_window_visible(False)
    await settle(LONG)
    assert process.calls == []
    await shell.ws.close()
    await settle()
    assert process.calls == ["end"]


@pytest.mark.asyncio
async def test_a_prompt_lost_with_its_shell_holds_nothing(
    host: Host, process: FakeProcess, http, monkeypatch: pytest.MonkeyPatch
):
    fake_install(monkeypatch, host)
    shell = await shell_of(host, http)
    await shell.send({"type": "install", "url": "owner/repo"})
    await shell.next_json("installPrompt")
    await shell.ws.close()
    await settle()
    host.set_window_visible(False)
    await settle(LONG)
    assert process.calls == ["end"]


# --- the other way to be hidden: minimized (GTK) ----------------------------------------------


@pytest.mark.asyncio
async def test_a_minimized_window_counts_as_hidden_until_restored(host: Host, process: FakeProcess):
    host.set_window_minimized(True)
    await settle(LONG)
    assert process.calls == ["end"]
    host.set_window_minimized(False)
    assert process.calls == ["end", "reload"]


@pytest.mark.asyncio
async def test_hidden_both_ways_reloads_only_when_neither_holds(host: Host, process: FakeProcess):
    host.set_window_minimized(True)
    host.set_window_visible(False)
    await settle(LONG)
    host.set_window_minimized(False)
    assert process.calls == ["end"]
    host.set_window_visible(True)
    assert process.calls == ["end", "reload"]
