"""While the web process is ended: no crash handling, requests still served, and `hello` says
who unloads (see `tests/unload_support.py`)."""

import logging
from pathlib import Path
from typing import Any

import pytest

from tests.test_host import FakeWindow, connect, write_dev_plugin
from tests.unload_support import LONG, FakeProcess, Start, settle, shell_of
from tidalviz.host import Host

pytest_plugins = ["tests.unload_support"]


# --- a deliberate end is no crash ---------------------------------------------------------


@pytest.mark.asyncio
async def test_ending_disables_nothing_and_logs_no_problem(
    start: Start,
    process: FakeProcess,
    window: FakeWindow,
    http,
    caplog: pytest.LogCaptureFixture,
):
    h = await start(hang_after=0.3, delay=1)
    # A shell that never said it was hidden, and goes on beating while its process dies.
    shell = await shell_of(h, http)
    await shell.send({"type": "heartbeat", "t": 1})
    h.set_window_visible(False)
    await settle()
    assert process.calls == ["end"]
    await shell.send({"type": "heartbeat", "t": 2})
    await settle(0.6)
    assert window.calls == []  # no recovery
    assert not any(v["disabled"] for v in h.visualizers())
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.asyncio
async def test_the_reloaded_shell_is_watched_again_and_keeps_its_plugin(
    start: Start, window: FakeWindow, http
):
    h = await start(hang_after=0.3)
    old = await shell_of(h, http)
    h.set_window_visible(False)
    await settle(LONG)
    await old.ws.close()
    h.set_window_visible(True)
    new = await connect(h, http)
    await new.next_json("hello")
    for t in range(4):
        await new.send({"type": "heartbeat", "t": t})
        await settle(0.15)
    assert window.calls == []
    await settle(0.6)
    assert window.calls == ["recover"]  # silent now: a real hang is still caught
    assert not any(v["disabled"] for v in h.visualizers())  # the end was no first hang


@pytest.mark.asyncio
async def test_analysis_pauses_while_ended_and_frames_resume_for_the_new_shell(host: Host, http):
    await shell_of(host, http)
    host.set_window_visible(False)
    await settle(LONG)
    assert host.pipeline is not None and host.pipeline.paused
    host.set_window_visible(True)
    new = await shell_of(host, http)
    assert not host.pipeline.paused
    assert await new.count_frames(0.3) > 10


# --- requests while ended ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_choices_made_while_ended_are_there_on_reload(host: Host, process: FakeProcess, http):
    host.set_window_visible(False)
    await settle(LONG)
    other = await shell_of(host, http, visible=False)
    await other.send({"type": "select", "key": "builtin/orbit"})
    await other.send({"type": "setSource", "id": "synthetic:click120"})
    await other.next_json("sources")
    await other.ws.close()
    assert process.calls == ["end"]  # nothing but a show brings the page back
    host.set_window_visible(True)
    hello = await (await connect(host, http)).next_json("hello")
    assert hello["active"] == "builtin/orbit" and hello["activeSource"] == "synthetic:click120"


@pytest.mark.asyncio
async def test_a_dev_folder_added_while_ended_is_there_on_reload(
    host: Host, process: FakeProcess, http, tmp_path: Path
):
    host.set_window_visible(False)
    await settle(LONG)
    folder = tmp_path / "mine"
    write_dev_plugin(folder)
    other = await shell_of(host, http, visible=False)
    await other.send({"type": "addFolder", "path": str(folder)})
    await other.next_json("visualizers")
    assert process.calls == ["end"]
    host.set_window_visible(True)
    hello = await (await connect(host, http)).next_json("hello")
    assert any(v["id"] == "pulse" and v["dev"] for v in hello["visualizers"])


@pytest.mark.asyncio
async def test_files_opened_while_ended_play_and_their_notice_waits(
    start: Start, process: FakeProcess, http, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("tidalviz.host.player_available", lambda: False)
    h = await start()
    await shell_of(h, http)
    h.set_window_visible(False)
    await settle(LONG)
    await h.open_paths([Path("/nowhere/song.flac")])
    assert process.calls == ["end"]
    h.set_window_visible(True)
    new = await connect(h, http)
    assert "Cannot open files" in (await new.next_json("status"))["text"]


@pytest.mark.asyncio
async def test_quit_while_ended(host: Host, window: FakeWindow, process: FakeProcess, http):
    host.set_window_visible(False)
    await settle(LONG)
    other = await shell_of(host, http, visible=False)
    await other.send({"type": "window", "action": "quit"})
    await settle()
    assert window.calls == ["quit"] and process.calls == ["end"]
    await host.stop()
    host.set_window_visible(True)  # a late event from a closing window
    assert process.calls == ["end"]


@pytest.mark.asyncio
async def test_a_countdown_running_at_quit_never_fires(host: Host, process: FakeProcess):
    host.set_window_visible(False)
    await host.stop()
    await settle(LONG)
    assert process.calls == []


# --- who unloads ------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("ours", [True, False])
async def test_hello_says_whether_the_host_does_the_unloading(start: Start, http, ours: bool):
    h = await start(**({} if ours else {"web_process": None}))
    hello = await (await connect(h, http)).next_json("hello")
    assert hello["hostUnloads"] is ours


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "keep"),
    [({}, False), ({"dev": True}, True), ({"bench_key": "builtin/bars"}, True)],
    ids=["normal", "dev", "bench"],
)
async def test_hello_says_whether_unloading_is_allowed_at_all(
    start: Start, http, options: dict[str, Any], keep: bool
):
    h = await start(web_process=None, **options)  # macOS: the shell unloads, so it must know
    hello = await (await connect(h, http)).next_json("hello")
    assert hello["keepLoaded"] is keep


@pytest.mark.asyncio
async def test_without_a_web_process_to_end_nothing_is_timed(start: Start, process: FakeProcess):
    h = await start(web_process=None)
    h.set_window_visible(False)
    await settle(LONG)
    assert process.calls == []
