"""tools.footprint_app `js` runs in a real WebKit view under a CSP that forbids eval (no window)."""

import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest


def webkit_gi() -> Any:
    """`gi` with GTK 3 and WebKit2 4.1, or a skip where either is missing."""
    gi = pytest.importorskip("gi")
    try:
        gi.require_version("Gtk", "3.0")
        gi.require_version("WebKit2", "4.1")
    except ValueError as e:
        pytest.skip(str(e))
    return gi


webkit_gi()

CSP = "<meta http-equiv='Content-Security-Policy' content=\"default-src 'self'\">"


@pytest.fixture(scope="module")
def view() -> Any:
    from gi.repository import GLib, Gtk, WebKit2

    if not Gtk.init_check()[0]:
        pytest.skip("no display")
    web = WebKit2.WebView()  # never put in a window, so nothing is shown
    loaded: list[bool] = []
    web.connect(
        "load-changed", lambda _v, e: e == WebKit2.LoadEvent.FINISHED and loaded.append(True)
    )
    web.load_html(f"<html><head>{CSP}</head><body></body></html>", "http://127.0.0.1/")
    end = time.monotonic() + 20
    while not loaded and time.monotonic() < end:
        GLib.MainContext.default().iteration(False)
    assert loaded, "page did not load"
    return web


def call_off_the_main_loop(fn: Any) -> Any:
    """Run `fn` in a thread (as the control server does) while this thread runs the GTK loop."""
    from gi.repository import GLib

    out: dict[str, Any] = {}

    def work() -> None:
        try:
            out["value"] = fn()
        except BaseException as e:
            out["error"] = e

    t = threading.Thread(target=work, daemon=True)
    t.start()
    end = time.monotonic() + 30
    while t.is_alive() and time.monotonic() < end:
        GLib.MainContext.default().iteration(False)
    assert not t.is_alive()
    if "error" in out:
        raise out["error"]
    return out["value"]


def test_js_returns_the_value_as_a_string_although_the_page_forbids_eval(view: Any):
    from tools import footprint_app as fa

    assert call_off_the_main_loop(lambda: fa.run_js(view, "'o' + 'k'")) == "ok"
    assert call_off_the_main_loop(lambda: fa.run_js(view, "JSON.stringify({a: 1})")) == '{"a":1}'
    # the page really does refuse eval, which is what pywebview's evaluate_js wraps code in
    refused = "try { eval('1'); 'allowed' } catch (e) { e.name }"
    assert call_off_the_main_loop(lambda: fa.run_js(view, refused)) == "EvalError"


def test_a_js_error_is_raised_not_returned(view: Any):
    from tools import footprint_app as fa

    with pytest.raises(RuntimeError, match="nope"):
        call_off_the_main_loop(lambda: fa.run_js(view, "throw new Error('nope')"))


def test_a_view_that_cannot_evaluate_fails_at_once_instead_of_timing_out():
    from tools import footprint_app as fa

    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="evaluate_javascript"):
        call_off_the_main_loop(lambda: fa.run_js(object(), "1"))
    assert time.monotonic() - t0 < 5


def test_the_control_commands_js_and_key_reach_the_window_through_run_js(view: Any):
    gtk = pytest.importorskip("webview.platforms.gtk")

    from tools import footprint_app as fa

    gtk.BrowserView.instances["stand-in"] = SimpleNamespace(webview=view)
    fa._win = SimpleNamespace(uid="stand-in")  # pyright: ignore[reportPrivateUsage]
    try:
        listen = "window.k = ''; document.body.addEventListener('keydown', e => k += e.key); 'ok'"
        assert call_off_the_main_loop(lambda: fa.handle({"cmd": "js", "code": listen})) == "ok"
        call_off_the_main_loop(lambda: fa.handle({"cmd": "key", "key": "n"}))
        assert call_off_the_main_loop(lambda: fa.handle({"cmd": "js", "code": "k"})) == "n"
    finally:
        del gtk.BrowserView.instances["stand-in"]
        fa._win = None  # pyright: ignore[reportPrivateUsage]
