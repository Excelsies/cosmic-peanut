"""End to end: Playwright WebKit drives the real shell, SDK and plugins against a real host.

The host runs the synthetic source, so results are repeatable. WebKit throttles a never-clicked
cross-origin iframe to 20 Hz (tools/spike/REPORT.md), so each test clicks the stage, as the
app's native click does.

    uv run pytest -m e2e
"""

import asyncio
import re
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, sync_playwright

from tests.test_host import BUILTINS, FakeWindow, write_dev_plugin
from tidalviz.host import Host

pytestmark = pytest.mark.e2e


class RunningHost:
    """A Host on its own event-loop thread (the app's layout), recording shell messages."""

    def __init__(self, root: Path) -> None:
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.host = Host(
            root=root, builtin_dirs=BUILTINS, source_id="synthetic:demo", window=FakeWindow()
        )
        self.seen: list[dict[str, Any]] = []
        handler = self.host._on_message  # pyright: ignore[reportPrivateUsage]

        def record(client: Any, msg: dict[str, Any]) -> None:
            self.seen.append(msg)
            handler(client, msg)

        self.host.servers.control._on_message = record  # pyright: ignore[reportPrivateUsage]

    def run(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=10)

    def last(self, type_: str) -> dict[str, Any] | None:
        return next((m for m in reversed(self.seen) if m["type"] == type_), None)


@pytest.fixture
def running(tmp_path: Path) -> Iterator[RunningHost]:
    rh = RunningHost(tmp_path / "home")
    yield rh
    rh.run(rh.host.stop())
    rh.loop.call_soon_threadsafe(rh.loop.stop)


@pytest.fixture
def page() -> Iterator[Page]:
    with sync_playwright() as p:
        browser = p.webkit.launch()
        pg = browser.new_page(viewport={"width": 1280, "height": 720})
        yield pg
        browser.close()


def open_shell(rh: RunningHost, page: Page) -> None:
    rh.run(rh.host.start())
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(rh.host.servers.shell_url)
    page.wait_for_selector("#stage iframe", timeout=10_000)
    # Once the plugin reports its (throttled) rate the shell lets a click through to it.
    page.get_by_role("button", name="Got it").click()  # first-launch photosensitivity notice
    wait_for(
        page, lambda: (p := rh.last("perf")) is not None and (p["throttled"] or p["fps"] >= 50)
    )
    page.mouse.click(640, 360)
    assert not errors, errors


def wait_for(page: Page, cond: Any, timeout_ms: int = 8000) -> None:
    for _ in range(timeout_ms // 100):
        if cond():
            return
        page.wait_for_timeout(100)  # never time.sleep: it stalls the page (spike)
    raise AssertionError("condition not met in time")


def test_loads_the_active_visualizer_and_renders_at_display_rate(running: RunningHost, page: Page):
    open_shell(running, page)
    wait_for(page, lambda: (p := running.last("perf")) is not None and p["fps"] >= 50)
    perf = running.last("perf")
    assert perf is not None and perf["key"] == running.host.settings.data["active"]


def test_next_key_switches_and_persists_the_selection(running: RunningHost, page: Page):
    open_shell(running, page)
    wait_for(page, lambda: running.host.settings.data["active"] is not None)
    before = running.host.settings.data["active"]
    page.keyboard.press("n")
    wait_for(page, lambda: running.host.settings.data["active"] != before)
    after = running.host.settings.data["active"]
    wait_for(page, lambda: (p := running.last("perf")) is not None and p["key"] == after)


def test_parameter_changes_reach_the_host(running: RunningHost, page: Page):
    open_shell(running, page)
    wait_for(page, lambda: running.last("perf") is not None)
    page.get_by_role("button", name="Parameters").click()
    first = page.locator("#params input[type=range]").first
    first.focus()
    page.keyboard.press("ArrowRight")
    wait_for(page, lambda: running.last("params") is not None)
    key = running.host.settings.data["active"]
    assert running.host.settings.params_for(key)


def rgba(css: str) -> tuple[float, float, float, float]:
    """(r, g, b) in 0-255 and alpha in 0-1; WebKit gives `color-mix()` as `color(srgb ...)` in 0-1."""
    nums = [float(n) for n in re.findall(r"-?\d*\.?\d+", css)]
    scale = 1.0 if css.startswith("color(") else 255.0
    r, g, b, *rest = nums
    a = rest[0] if rest else 1.0
    return (r * (255.0 / scale), g * (255.0 / scale), b * (255.0 / scale), a)


def test_opacity_sliders_are_independent_gated_by_transparent_and_persist(
    running: RunningHost, page: Page
):
    open_shell(running, page)
    page.get_by_role("button", name="Settings").click()
    layer = "getComputedStyle(document.querySelector('.viz-layer')).opacity"

    def backdrop() -> tuple[float, float, float, float]:
        return rgba(
            page.evaluate("getComputedStyle(document.getElementById('stage')).backgroundColor")
        )

    assert backdrop() == (0, 0, 0, 0)
    page.locator("#transparent").uncheck()
    assert page.locator("#background-opacity").is_disabled()
    assert page.locator("#visual-opacity").is_disabled()
    assert backdrop() == (0, 0, 0, 1) and page.evaluate(layer) == "1"
    page.locator("#transparent").check()
    page.locator("#visual-opacity").focus()
    page.keyboard.press("Home")
    wait_for(page, lambda: running.host.settings.data["visualOpacity"] == 0.1)
    assert page.evaluate(layer) == "0.1"
    assert backdrop() == (0, 0, 0, 0)
    assert running.host.settings.data["backgroundOpacity"] == 0
    page.locator("#background-opacity").focus()
    page.keyboard.press("End")
    wait_for(page, lambda: running.host.settings.data["backgroundOpacity"] == 1)
    assert backdrop() == (0, 0, 0, 1) and page.evaluate(layer) == "0.1"


def test_hot_reload_swaps_in_the_edited_plugin(running: RunningHost, page: Page, tmp_path: Path):
    folder = tmp_path / "live"
    write_dev_plugin(folder)
    main = folder / "src" / "main.js"
    main.write_text('document.title = "version 1";\nexport default () => ({ frame() {} });\n')
    key = running.host.use_dev_folder(folder)
    open_shell(running, page)
    wait_for(page, lambda: (p := running.last("perf")) is not None and p["key"] == key)
    assert any(f.title() == "version 1" for f in page.frames[1:])
    page.wait_for_timeout(300)  # let the watcher settle
    main.write_text('document.title = "version 2";\nexport default () => ({ frame() {} });\n')
    # The shell loads the edited plugin in a fresh iframe and swaps it in once ready.
    wait_for(page, lambda: any(f.title() == "version 2" for f in page.frames[1:]))


def test_a_hidden_window_unloads_the_visualizer_and_loads_it_again_when_shown(
    running: RunningHost, page: Page
):
    running.host.settings.update({"unloadHiddenSeconds": 2})
    open_shell(running, page)
    key = running.host.settings.data["active"]

    def show(visible: bool) -> None:
        running.loop.call_soon_threadsafe(running.host.set_window_visible, visible)

    def frames() -> int:
        return page.locator("#stage iframe").count()

    show(False)
    wait_for(page, lambda: frames() == 0)
    running.seen.clear()
    page.wait_for_timeout(1500)  # nothing comes back while hidden
    assert frames() == 0
    assert not [m for m in running.seen if m["type"] in ("pluginError", "select", "perf")]
    show(True)
    wait_for(page, lambda: (p := running.last("perf")) is not None and p["key"] == key)
    assert frames() == 1 and page.locator("#error").is_hidden()
    assert running.host.settings.data["active"] == key
    assert not next(v for v in running.host.visualizers() if v["key"] == key)["disabled"]
