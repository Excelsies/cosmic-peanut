"""The real app, started for tools.footprint: same entry as `tidalviz`, plus a control socket.

    python -m tools.footprint_app --ctl DIR [--probe FILE] -- <tidalviz arguments>

Nothing in the product is changed on disk; this process patches three things in memory:
`Host.start` (writes ``ports.json`` with the pid and shell URL once the servers are up),
`webview.create_window` (records when the window is shown and loaded) and `webview.start` (runs
the control server in the thread pywebview offers, and turns SIGTERM into a clean window close).
With ``--probe`` it also adds that JavaScript as a document-start user script to every frame of
the shell's web view (GTK only), which is how the switch timeline is measured.

What perturbs the measurement (all of it only exists when the option is given or in this launcher):
- the launcher patches `Host.start`, `webview.create_window/start`, aiohttp's
  `RequestHandler.log_access`, `settings.atomic_write_json` and `GtkWindow.click_plugin` with thin
  timing wrappers, and runs a control server thread (a few idle wakeups);
- ``--probe`` hooks `HTMLCanvasElement.getContext` and its width/height setters, WebGL compile/link
  calls, every WebGL and 2D draw call (a timestamp once per animation frame), `MessagePort.postMessage`, `WebSocket`, `Element.setAttribute`, runs an extra
  requestAnimationFrame loop in every frame and posts a batch to the shell every 500 ms;
- the `host_stats` logs are bounded (`BoundedLog`), so a long run cannot grow them without limit;
- with ``--harness`` (always, under the harness) one more thread in the host, waking once a second;
- the harness reads `smaps` of every process every 5-30 s, which takes the target's mmap lock briefly;
- ``--tracemalloc`` slows Python and raises host memory by tens of MB;
- ``--allow-ptrace`` (prctl PR_SET_PTRACER_ANY) lets any process of this user attach: off by default.

With ``--harness`` a watchdog thread ends the process when the harness that started it is gone, or
after ``--max-seconds`` (``footprint_life.watch_harness``).

The control socket (``DIR/ctl.sock``, one JSON object per line) answers: ``{"cmd": "marks"}``,
``{"cmd": "js", "code": "..."}`` (evaluated in the shell page, result as a string),
``{"cmd": "key", "key": "n"}`` (a synthetic keydown on the shell) and ``{"cmd": "quit"}``. Both go
through WebKit's ``evaluate_javascript``, which the shell's CSP does not apply to (GTK only).
"""

import argparse
import contextlib
import ctypes
import json
import os
import signal
import socketserver
import sys
import threading
import time
from pathlib import Path
from typing import Any

from tools import footprint_life as life

PR_SET_PTRACER, PR_SET_PTRACER_ANY = 0x59616D61, -1

marks: dict[str, float] = {}  # epoch seconds
_win: Any = None


def mark(name: str) -> None:
    marks.setdefault(name, time.time())


class BoundedLog(list[Any]):
    """A list that keeps only the newest `cap` rows and counts what it dropped."""

    def __init__(self, cap: int = 20_000) -> None:
        super().__init__()
        self.cap = cap
        self.dropped = 0

    def append(self, row: Any) -> None:
        super().append(row)
        if len(self) > self.cap:
            del self[0]
            self.dropped += 1


host_stats: dict[str, BoundedLog] = {
    "settings_saves": BoundedLog(),
    "requests": BoundedLog(),
    "clicks": BoundedLog(),
}


def timed_wrapper(fn: Any, store: list[Any], *, detail: Any = None) -> Any:
    """Wrap `fn` so each call appends [epoch_start, duration_s] (plus `detail(args)`) to `store`."""

    def wrapper(*a: Any, **kw: Any) -> Any:
        t0, c0 = time.time(), time.perf_counter()
        try:
            return fn(*a, **kw)
        finally:
            row = [t0, time.perf_counter() - c0]
            if detail is not None:
                row.append(detail(a, kw))
            store.append(row)

    wrapper.footprint_wrapper = True  # type: ignore[attr-defined]
    return wrapper


def assert_bound(targets: list[tuple[Any, str]]) -> None:
    """Fail loudly if any patched call site is not our wrapper (a renamed or moved target)."""
    for owner, name in targets:
        if not getattr(getattr(owner, name, None), "footprint_wrapper", False):
            raise RuntimeError(f"footprint wrapper is not bound to {owner.__name__}.{name}")


def inspect_process() -> dict[str, Any]:
    """What this interpreter holds: modules, threads, numpy arrays (count, bytes, biggest)."""
    import gc

    import numpy as np

    arrays = [o for o in gc.get_objects() if isinstance(o, np.ndarray) and o.base is None]
    arrays.sort(key=lambda a: -a.nbytes)
    tops = sorted({m.split(".")[0] for m in sys.modules})
    return {
        "modules": len(sys.modules),
        "top_level": tops,
        "loaded": {
            k: k in sys.modules
            for k in (
                "gi.repository.Gst",
                "gi.repository.GstApp",
                "numpy",
                "scipy",
                "webview",
                "catap",
                "dulwich",
                "watchfiles",
                "jsonschema",
                "psutil",
                "aiohttp",
                "websockets",
                "gi.repository.WebKit2",
                "gi.repository.Gtk",
            )
        },
        "threads": [[t.name, t.native_id, t.daemon] for t in threading.enumerate()],
        "ndarrays": {
            "count": len(arrays),
            "total_bytes": sum(a.nbytes for a in arrays),
            "biggest": [[list(a.shape), str(a.dtype), a.nbytes] for a in arrays[:12]],
        },
    }


def allow_ptrace() -> None:  # opt-in: ``--allow-ptrace``
    """Let a sampling profiler we did not start attach to this process (ptrace_scope 1)."""
    with contextlib.suppress(Exception):
        ctypes.CDLL(None).prctl(PR_SET_PTRACER, PR_SET_PTRACER_ANY, 0, 0, 0)


def run_js(view: Any, code: str, timeout: float = 45.0) -> str:
    """Evaluate `code` in `view` from any thread but the GTK one; the result as a string.

    WebKit's own `evaluate_javascript` is not subject to the page's CSP. pywebview's
    `evaluate_js` wraps the code in `eval()`, which the shell's CSP refuses.
    """
    from gi.repository import GLib  # type: ignore[import-not-found]

    done = threading.Event()
    values: list[str] = []
    errors: list[Exception] = []

    def finished(source: Any, result: Any, _data: Any) -> None:
        try:
            values.append(source.evaluate_javascript_finish(result).to_string())
        except Exception as e:  # handed to the caller's thread
            errors.append(e)
        done.set()

    def start() -> bool:
        try:
            view.evaluate_javascript(code, -1, None, None, None, finished, None)
        except Exception as e:
            errors.append(e)
            done.set()
        return False  # run once

    GLib.idle_add(start)
    if not done.wait(timeout):
        raise TimeoutError(f"evaluate_javascript gave no result in {timeout:g} s")
    if errors:
        raise RuntimeError(f"evaluate_javascript: {errors[0]}")
    return values[0]


def shell_js(code: str) -> str:
    """`run_js` in the app window's web view."""
    from webview.platforms import gtk  # type: ignore[import-untyped]

    return run_js(gtk.BrowserView.instances[_win.uid].webview, code)


def handle(req: dict[str, Any]) -> Any:
    cmd = req.get("cmd")
    if cmd == "marks":
        return marks
    if cmd == "modules":
        return inspect_process()
    if cmd == "host_stats":
        return {**host_stats, "dropped": {k: v.dropped for k, v in host_stats.items()}}
    if cmd == "js":
        return shell_js(req["code"])
    if cmd == "key":
        key = json.dumps(req["key"])
        return shell_js(
            "document.body.dispatchEvent(new KeyboardEvent('keydown',"
            f"{{key:{key},bubbles:true,cancelable:true}})); 1"
        )
    if cmd == "tracemalloc":
        import tracemalloc

        snap = tracemalloc.take_snapshot()
        numpy_only = snap.filter_traces([tracemalloc.DomainFilter(True, 389047)])  # numpy's domain
        return {
            "numpy": {
                "total_mb": sum(s.size for s in numpy_only.statistics("filename")) / 2**20,
                "by_line": [
                    [f"{s.traceback[0].filename}:{s.traceback[0].lineno}", s.size, s.count]
                    for s in numpy_only.statistics("lineno")[:20]
                ],
            },
            "total_mb": sum(s.size for s in snap.statistics("filename")) / 2**20,
            "by_file": [
                [str(s.traceback[0].filename), s.size, s.count]
                for s in snap.statistics("filename")[:40]
            ],
            "by_line": [
                [f"{s.traceback[0].filename}:{s.traceback[0].lineno}", s.size, s.count]
                for s in snap.statistics("lineno")[:40]
            ],
        }
    if cmd == "quit":
        threading.Thread(target=_win.destroy, daemon=True).start()
        return True
    raise ValueError(f"unknown command {cmd!r}")


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        for line in self.rfile:
            try:
                out: dict[str, Any] = {"ok": True, "result": handle(json.loads(line))}
            except Exception as e:  # reported to the caller, which decides
                out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            self.wfile.write((json.dumps(out) + "\n").encode())
            self.wfile.flush()


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def serve(sock_path: Path) -> None:
    sock_path.unlink(missing_ok=True)
    srv = _Server(str(sock_path), _Handler)
    threading.Thread(target=srv.serve_forever, name="footprint-ctl", daemon=True).start()


def apply_webkit_tweaks(view: Any, cache_model: str | None, settings: list[str]) -> None:
    """Experiment knobs, applied to the web view before it loads anything (GTK only)."""
    import gi

    gi.require_version("WebKit2", "4.1")
    from gi.repository import WebKit2  # type: ignore[import-not-found]

    if cache_model:
        view.get_context().set_cache_model(getattr(WebKit2.CacheModel, cache_model.upper()))
    props = view.get_settings()
    for item in settings:
        name, _, raw = item.partition("=")
        value: Any = {"true": True, "false": False}.get(raw.lower(), raw)
        props.set_property(name.replace("-", "_"), value)


def install_patches(
    ctl: Path,
    probe: Path | None,
    shell_url: str | None = None,
    cache_model: str | None = None,
    webkit_settings: list[str] | None = None,
) -> None:
    import webview  # type: ignore[import-untyped]

    import tidalviz.host as host_mod

    ports = ctl / "ports.json"
    orig_host_start = host_mod.Host.start

    async def host_start(self: Any) -> None:
        await orig_host_start(self)
        mark("host_started")
        ports.write_text(json.dumps({"pid": os.getpid(), "shell": self.servers.shell_url}))

    host_mod.Host.start = host_start  # type: ignore[method-assign]

    # Host-side measurements, all by wrapping in this process (nothing under src/ is edited):
    import aiohttp.web_protocol as web_protocol

    import tidalviz.settings as settings_mod

    settings_mod.atomic_write_json = timed_wrapper(
        settings_mod.atomic_write_json, host_stats["settings_saves"]
    )  # type: ignore[assignment]
    orig_log_access = web_protocol.RequestHandler.log_access

    def log_access(self: Any, request: Any, response: Any, t: float) -> None:
        host_stats["requests"].append(
            [time.time(), request.path, response.status, getattr(response, "body_length", 0)]
        )
        orig_log_access(self, request, response, t)

    log_access.footprint_wrapper = True  # type: ignore[attr-defined]
    web_protocol.RequestHandler.log_access = log_access  # type: ignore[method-assign]
    bound: list[tuple[Any, str]] = [
        (settings_mod, "atomic_write_json"),
        (web_protocol.RequestHandler, "log_access"),
    ]
    if sys.platform == "linux":
        import tidalviz.window_gtk as wg

        wg.GtkWindow.click_plugin = timed_wrapper(  # type: ignore[method-assign]
            wg.GtkWindow.click_plugin, host_stats["clicks"]
        )
        bound.append((wg.GtkWindow, "click_plugin"))
    assert_bound(bound)

    orig_create = webview.create_window

    def create_window(*a: Any, **kw: Any) -> Any:
        global _win
        if shell_url:
            a = (a[0], shell_url, *a[2:])
        _win = orig_create(*a, **kw)
        mark("window_created")
        _win.events.shown += lambda: mark("shown")
        _win.events.loaded += lambda: mark("loaded")
        return _win

    webview.create_window = create_window

    orig_start = webview.start

    def start(*a: Any, **kw: Any) -> Any:
        from gi.repository import GLib  # type: ignore[import-not-found]

        def stop() -> bool:
            _win.destroy()
            return False

        for sig in (signal.SIGTERM, signal.SIGINT):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, stop)
        return orig_start(lambda: serve(ctl / "ctl.sock"), *a, **kw)

    webview.start = start

    if probe is not None or cache_model or webkit_settings:
        from webview.platforms import gtk  # type: ignore[import-untyped]

        source = probe.read_text() if probe else None
        orig_init = gtk.BrowserView.__init__

        def init(self: Any, *a: Any, **kw: Any) -> None:
            orig_init(self, *a, **kw)
            if source:
                wk = gtk.webkit
                script = wk.UserScript.new(
                    source,
                    wk.UserContentInjectedFrames.ALL_FRAMES,
                    wk.UserScriptInjectionTime.START,
                )
                self.manager.add_script(script)
            apply_webkit_tweaks(self.webview, cache_model, webkit_settings or [])

        gtk.BrowserView.__init__ = init


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ctl", type=Path, required=True, help="directory for ports.json and ctl.sock")
    ap.add_argument(
        "--probe", type=Path, help="JavaScript injected at document start in all frames"
    )
    ap.add_argument("--tracemalloc", action="store_true", help="trace Python allocations")
    ap.add_argument("--shell-url", help="load this URL instead of the shell page (cost baselines)")
    ap.add_argument(
        "--cgroup", type=Path, help="move this process into that (existing) cgroup first"
    )
    ap.add_argument("--allow-ptrace", action="store_true", help="PR_SET_PTRACER_ANY (for py-spy)")
    ap.add_argument(
        "--harness", type=int, nargs=2, metavar=("PID", "START"), help="exit when it is gone"
    )
    ap.add_argument("--max-seconds", type=float, default=3600.0, help="with --harness: exit then")
    ap.add_argument("--cache-model", help="WebKit cache model: document_viewer, web_browser, ...")
    ap.add_argument("--webkit-setting", action="append", default=[], metavar="NAME=VALUE")
    ap.add_argument("app_args", nargs="*")
    args = ap.parse_args(argv)
    mark("launcher_start")
    if args.harness:  # first, so that a launch that hangs is covered too
        life.watch_harness(*args.harness, args.max_seconds, lambda: _win and _win.destroy())
    if args.cgroup:  # before WebKit spawns anything, so its processes inherit the cgroup
        (args.cgroup / "cgroup.procs").write_text(str(os.getpid()))
    if args.allow_ptrace:
        allow_ptrace()
    if args.tracemalloc:
        import tracemalloc

        tracemalloc.start(3)
    args.ctl.mkdir(parents=True, exist_ok=True)
    install_patches(args.ctl, args.probe, args.shell_url, args.cache_model, args.webkit_setting)
    from tidalviz.app import main as app_main

    mark("imports_done")
    app_main(args.app_args)
    mark("app_returned")
    (args.ctl / "marks.json").write_text(json.dumps(marks))


if __name__ == "__main__":
    main(sys.argv[1:])
