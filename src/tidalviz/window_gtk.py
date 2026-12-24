"""The pywebview/WebKitGTK window on Linux: the `WindowControl` pieces that differ from macOS.

GTK calls from other threads hop to the main loop with ``GLib.idle_add``. Keeping a window above
others is the compositor's job on Wayland (README → Linux).
"""
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false, reportMissingTypeStubs=false, reportAttributeAccessIssue=false, reportPrivateImportUsage=false

import logging
import os
from collections.abc import Callable, MutableMapping
from pathlib import Path
from typing import Any

from tidalviz.window import PyWebviewWindow

log = logging.getLogger(__name__)


NVIDIA_DRIVER = Path("/proc/driver/nvidia/version")


def configure_gl_environment(
    environ: MutableMapping[str, str] = os.environ, *, nvidia_marker: Path = NVIDIA_DRIVER
) -> None:
    """Work around NVIDIA in WebKitGTK; call before GTK starts.

    Explicit sync crashes it on launch under native Wayland; disabling it keeps the DMA-BUF path
    (NOTES.md → Linux support). ANGLE's parallel shader compile freezes the web process at every
    new WebGL context: the driver stops its compiler threads in 50 ms sleeps on the main thread.
    Only set when the NVIDIA driver is loaded; a value the user set wins.
    """
    if nvidia_marker.exists():
        environ.setdefault("__NV_DISABLE_EXPLICIT_SYNC", "1")
        environ.setdefault("ANGLE_FEATURE_OVERRIDES_ENABLED", "disableNativeParallelCompile")


def monitor_refresh_hz(widget: Any) -> float:
    """Refresh rate of the monitor showing a realized Gtk widget, in Hz; 0 when unknown."""
    window = widget.get_window()
    if window is None:
        return 0.0
    monitor = widget.get_display().get_monitor_at_window(window)
    return monitor.get_refresh_rate() / 1000 if monitor is not None else 0.0


TRANSPARENT_CSS = b"* { background-color: transparent; background-image: none; }"


def force_transparent_background(widget: Any) -> None:
    """Clear one widget's background above every stylesheet, the user's included.

    pywebview clears it at application priority. A theme in ``~/.config/gtk-3.0/gtk.css`` loads
    at user priority, which is higher, so one that colours ``.background`` left the window
    opaque. A provider on a widget's own style context styles that widget only.
    """
    from gi.repository import Gtk  # type: ignore[import-not-found]

    provider = Gtk.CssProvider()
    provider.load_from_data(TRANSPARENT_CSS)
    widget.get_style_context().add_provider(provider, Gtk.STYLE_PROVIDER_PRIORITY_USER + 1)


def _on_main(fn: Any) -> None:
    from gi.repository import GLib  # type: ignore[import-not-found]

    def run() -> bool:
        fn()
        return False  # run once

    GLib.idle_add(run)


class GtkWindow(PyWebviewWindow):
    """`WindowControl` for a pywebview GTK window."""

    _refresh_hz = 0.0
    on_minimized: Callable[[bool], object] | None = None  # set before `attach`
    on_closing: Callable[[], object] | None = None  # set before `attach`

    def attach(self, win: Any, *, borderless: bool) -> None:
        super().attach(win, borderless=borderless)
        win.events.before_show += self._clear_backgrounds
        win.events.before_show += self._watch_minimized
        win.events.closing += self._closing

    def _clear_backgrounds(self) -> None:
        """The window, its scrolled window and the web view each paint a background."""

        def go() -> None:
            webview = self._webview()
            for widget in (self.win.native, webview.get_parent(), webview):
                force_transparent_background(widget)

        _on_main(go)

    def _watch_minimized(self) -> None:
        """pywebview's minimized/restored events miss a change that comes with another."""

        def changed(_window: Any, event: Any) -> bool:
            from gi.repository import Gdk  # type: ignore[import-not-found]

            iconified = Gdk.WindowState.ICONIFIED
            if event.changed_mask & iconified and self.on_minimized is not None:
                self.on_minimized(bool(event.new_window_state & iconified))
            return False  # GTK goes on handling it

        _on_main(lambda: self.win.native.connect("window-state-event", changed))

    def _closing(self) -> None:
        """Runs on the GTK thread before the window goes. Returns None: False would refuse the
        close, which nothing here does (nor is `confirm_close` on)."""
        if self.on_closing is not None:
            self.on_closing()

    def end_web_process(self) -> None:
        _on_main(lambda: self._webview().terminate_web_process())

    def reload_page(self) -> None:
        """Starts a new web process after `end_web_process`."""
        _on_main(lambda: self._webview().reload())

    def _webview(self) -> Any:
        from webview.platforms.gtk import BrowserView  # type: ignore[import-untyped]

        return BrowserView.instances[self.win.uid].webview

    def borderless(self) -> None:
        def go() -> None:
            self._borderless = not self._borderless
            self.win.native.set_decorated(not self._borderless)

        _on_main(go)

    def click_plugin(self) -> None:
        """One synthetic click into the web view (no pointer move) to lift WebKit's iframe
        rAF throttle. The shell ignores pointer events on the plugin iframe, so it's inert."""

        def go() -> None:
            from gi.repository import Gdk  # type: ignore[import-not-found]

            wv = self._webview()
            alloc = wv.get_allocation()
            seat = Gdk.Display.get_default().get_default_seat()
            for kind in (Gdk.EventType.BUTTON_PRESS, Gdk.EventType.BUTTON_RELEASE):
                ev = Gdk.Event.new(kind)
                ev.window = wv.get_window()
                ev.button = 1
                ev.x, ev.y = alloc.width / 2, alloc.height / 2
                ev.set_device(seat.get_pointer())
                wv.event(ev)

        _on_main(go)

    def refresh_hz(self) -> float:
        """The window's monitor refresh rate as of the previous call (0 = unknown). Each call
        queues a fresh read on the GTK thread, so polling follows the window across monitors."""

        def go() -> None:
            self._refresh_hz = monitor_refresh_hz(self.win.native)

        _on_main(go)
        return self._refresh_hz

    def recover_webview(self) -> None:
        """A hung plugin shares the shell's WebContent process; kill it, then reload."""

        def go() -> None:
            wv = self._webview()
            wv.terminate_web_process()
            wv.reload()

        _on_main(go)
