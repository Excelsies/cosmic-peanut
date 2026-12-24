"""GTK window environment (Linux); the window itself is thin platform code, like `window.py`."""

from pathlib import Path
from typing import Any

import pytest

from tidalviz import window_gtk
from tidalviz.window_gtk import (
    GtkWindow,
    configure_gl_environment,
    force_transparent_background,
    monitor_refresh_hz,
)

VAR = "__NV_DISABLE_EXPLICIT_SYNC"
ANGLE = "ANGLE_FEATURE_OVERRIDES_ENABLED"


def test_disables_nvidia_explicit_sync_when_the_nvidia_driver_is_loaded(tmp_path: Path):
    marker = tmp_path / "version"
    marker.write_text("NVRM version: ...")
    env: dict[str, str] = {}
    configure_gl_environment(env, nvidia_marker=marker)
    assert env[VAR] == "1"


def test_turns_off_angle_parallel_shader_compile_on_nvidia(tmp_path: Path):
    marker = tmp_path / "version"
    marker.write_text("NVRM version: ...")
    env: dict[str, str] = {}
    configure_gl_environment(env, nvidia_marker=marker)
    assert env == {VAR: "1", ANGLE: "disableNativeParallelCompile"}


def test_leaves_the_environment_alone_without_the_nvidia_driver(tmp_path: Path):
    env: dict[str, str] = {}
    configure_gl_environment(env, nvidia_marker=tmp_path / "missing")
    assert env == {}


def test_a_value_the_user_set_wins(tmp_path: Path):
    marker = tmp_path / "version"
    marker.write_text("x")
    env = {VAR: "0"}
    configure_gl_environment(env, nvidia_marker=marker)
    assert env[VAR] == "0"


@pytest.mark.parametrize("theirs", ["someOtherFeature:another", ""])
def test_angle_overrides_the_user_set_are_left_as_they_are(tmp_path: Path, theirs: str):
    marker = tmp_path / "version"
    marker.write_text("x")
    env = {ANGLE: theirs}
    configure_gl_environment(env, nvidia_marker=marker)
    assert env[ANGLE] == theirs


class _Monitor:
    def __init__(self, millihertz: int) -> None:
        self.millihertz = millihertz

    def get_refresh_rate(self) -> int:
        return self.millihertz


class _Display:
    def __init__(self, monitor: _Monitor | None) -> None:
        self.monitor = monitor
        self.asked: Any = None

    def get_monitor_at_window(self, window: Any) -> _Monitor | None:
        self.asked = window
        return self.monitor


class _Widget:
    """The two Gtk.Widget calls monitor_refresh_hz makes (GTK needs a display to run)."""

    def __init__(self, window: Any, display: _Display) -> None:
        self.window, self.display = window, display

    def get_window(self) -> Any:
        return self.window

    def get_display(self) -> _Display:
        return self.display


def test_reads_the_refresh_rate_of_the_monitor_showing_the_window():
    display = _Display(_Monitor(29_970))
    gdk_window = object()
    assert monitor_refresh_hz(_Widget(gdk_window, display)) == 29.97
    assert display.asked is gdk_window


def test_refresh_rate_is_0_when_unknown():
    assert monitor_refresh_hz(_Widget(None, _Display(_Monitor(60_000)))) == 0  # not realized
    assert monitor_refresh_hz(_Widget(object(), _Display(None))) == 0
    assert monitor_refresh_hz(_Widget(object(), _Display(_Monitor(0)))) == 0


def _gtk() -> Any:
    """Real GTK 3, or skip: it exists only with the `gtk` extra and needs a display."""
    gi = pytest.importorskip("gi")
    gi.require_version("Gdk", "3.0")
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gdk, Gtk  # type: ignore[import-not-found]

    if Gdk.Display.get_default() is None:
        pytest.skip("no display")
    return Gtk


def _background_alpha(gtk: Any, widget: Any) -> list[float]:
    ctx = widget.get_style_context()
    states = (gtk.StateFlags.NORMAL, gtk.StateFlags.BACKDROP)
    return [ctx.get_property("background-color", s).alpha for s in states]


def test_the_window_background_stays_transparent_under_a_user_stylesheet():
    """A theme in `~/.config/gtk-3.0/gtk.css` loads at user priority, above the application
    priority pywebview clears the background at."""
    gtk = _gtk()
    from webview.platforms.gtk import configure_transparency  # type: ignore[import-untyped]

    user = gtk.CssProvider()
    user.load_from_data(
        b".background { background-color: #0b0910; }"
        b" .background:backdrop { background-color: #120f1a; }"
    )
    screen = gtk.Window().get_screen()
    gtk.StyleContext.add_provider_for_screen(screen, user, gtk.STYLE_PROVIDER_PRIORITY_USER)
    try:
        win = gtk.Window()
        configure_transparency(win)
        assert _background_alpha(gtk, win) == [1, 1]  # the stylesheet wins over pywebview
        force_transparent_background(win)
        assert _background_alpha(gtk, win) == [0, 0]
    finally:
        gtk.StyleContext.remove_provider_for_screen(screen, user)


class _Event:
    """pywebview's `Event`: handlers subscribe with `+=`."""

    def __init__(self) -> None:
        self.handlers: list[Any] = []

    def __iadd__(self, handler: Any) -> "_Event":
        self.handlers.append(handler)
        return self


class _Events:
    def __init__(self) -> None:
        self.before_show = _Event()
        self.closing = _Event()


class _Native:
    """The Gtk.Window signal the minimize watch connects to."""

    def __init__(self) -> None:
        self.signals: dict[str, Any] = {}

    def connect(self, name: str, handler: Any) -> None:
        self.signals[name] = handler


class _Win:
    def __init__(self) -> None:
        self.events = _Events()
        self.native = _Native()


class _WebView:
    def get_parent(self) -> str:
        return "scrolled window"


def test_clears_the_window_and_both_web_view_layers_before_the_window_shows(
    monkeypatch: pytest.MonkeyPatch,
):
    cleared: list[Any] = []
    webview = _WebView()
    monkeypatch.setattr(window_gtk, "force_transparent_background", cleared.append)
    monkeypatch.setattr(window_gtk, "_on_main", lambda fn: fn())
    monkeypatch.setattr(GtkWindow, "_webview", lambda self: webview)
    win = _Win()
    GtkWindow().attach(win, borderless=False)
    assert cleared == []  # the native widgets do not exist yet
    for handler in win.events.before_show.handlers:
        handler()
    assert cleared == [win.native, "scrolled window", webview]


def _attached(monkeypatch: pytest.MonkeyPatch, webview: Any) -> tuple[GtkWindow, _Win]:
    monkeypatch.setattr(window_gtk, "force_transparent_background", lambda widget: None)
    monkeypatch.setattr(window_gtk, "_on_main", lambda fn: fn())
    monkeypatch.setattr(GtkWindow, "_webview", lambda self: webview)
    window, win = GtkWindow(), _Win()
    window.attach(win, borderless=False)
    for handler in win.events.before_show.handlers:
        handler()
    return window, win


class _State:
    def __init__(self, changed: Any, new: Any) -> None:
        self.changed_mask, self.new_window_state = changed, new


def test_minimize_and_restore_are_seen_even_with_another_change(monkeypatch: pytest.MonkeyPatch):
    _gtk()
    from gi.repository import Gdk  # type: ignore[import-not-found]

    window, win = _attached(monkeypatch, _WebView())
    seen: list[bool] = []
    window.on_minimized = seen.append
    changed = win.native.signals["window-state-event"]
    icon, focus = Gdk.WindowState.ICONIFIED, Gdk.WindowState.FOCUSED
    assert changed(win.native, _State(icon | focus, icon)) is False  # GTK goes on handling it
    changed(win.native, _State(focus, focus))  # not about minimizing
    changed(win.native, _State(icon | focus, focus))
    assert seen == [True, False]


def test_ending_and_reloading_the_page_drive_the_web_view(monkeypatch: pytest.MonkeyPatch):
    calls: list[str] = []

    class WebView(_WebView):
        def terminate_web_process(self) -> None:
            calls.append("terminate")

        def reload(self) -> None:
            calls.append("reload")

    window, _ = _attached(monkeypatch, WebView())
    window.end_web_process()
    window.reload_page()
    assert calls == ["terminate", "reload"]
