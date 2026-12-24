"""The host keeps few malloc arenas: every thread that allocates would otherwise get its own, and
what it frees stays resident in it (NOTES.md, "Free memory when hidden").

The effect is read from glibc itself (`malloc_info`), in a fresh interpreter: the limit is
process-wide and only holds if it is set before the threads are.
"""

import ctypes
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tidalviz import memory
from tidalviz.app import APP_ROOT

linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="glibc arenas")

# Arenas after 16 threads have allocated while all of them are alive.
COUNT = r"""
import ctypes, threading
libc = ctypes.CDLL(None)
libc.malloc.restype = libc.open_memstream.restype = ctypes.c_void_p
libc.free.argtypes = libc.fclose.argtypes = [ctypes.c_void_p]
libc.malloc_info.argtypes = [ctypes.c_int, ctypes.c_void_p]
barrier = threading.Barrier(16)
def work():
    p = libc.malloc(4000)
    barrier.wait()
    libc.free(p)
threads = [threading.Thread(target=work) for _ in range(16)]
[t.start() for t in threads]
[t.join() for t in threads]
buf, size = ctypes.c_char_p(), ctypes.c_size_t()
stream = libc.open_memstream(ctypes.byref(buf), ctypes.byref(size))
libc.malloc_info(0, stream)
libc.fclose(stream)
print(ctypes.string_at(buf, size.value).count(b"<heap nr="))
"""


def arenas_after(setup: str, **env: str) -> int:
    drop = ("MALLOC_ARENA_MAX", "GLIBC_TUNABLES", "DISPLAY", "WAYLAND_DISPLAY")
    clean = {k: v for k, v in os.environ.items() if k not in drop}
    out = subprocess.run(
        [sys.executable, "-c", setup + "\n" + COUNT],
        env={**clean, "GDK_BACKEND": "none", **env},  # no display even if GTK is reached
        cwd=APP_ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return int(out.stdout.split()[-1])


@linux
def test_threads_share_four_arenas_once_limited():
    assert arenas_after("") > 2  # what the limit is for
    assert arenas_after("from tidalviz import memory; assert memory.limit_arenas()") == 4


@linux
@pytest.mark.parametrize(
    "env",
    [{"MALLOC_ARENA_MAX": "6"}, {"GLIBC_TUNABLES": "glibc.malloc.arena_max=6"}],
)
def test_the_users_own_arena_setting_wins(env: dict[str, str]):
    n = arenas_after("from tidalviz import memory; assert not memory.limit_arenas()", **env)
    assert n == 6


@linux
def test_an_unrelated_glibc_tunable_still_gets_the_limit():
    setup = "from tidalviz import memory; assert memory.limit_arenas()"
    assert arenas_after(setup, GLIBC_TUNABLES="glibc.malloc.tcache_count=0") == 4


@linux
def test_the_app_limits_the_arenas_before_it_starts(tmp_path: Path):
    # `main` cannot reach a window: importing `webview` fails here, and GTK has no display.
    setup = f"""
import sys
sys.modules["webview"] = None
from tidalviz import app
try:
    app.main(["--home", {str(tmp_path)!r}, "--bench", "builtin/bars"])
except ImportError:
    pass
else:
    raise AssertionError("main went past the webview import")
"""
    assert arenas_after(setup) == 4


def test_a_libc_without_mallopt_warns_and_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", lambda _name: object())
    with caplog.at_level(logging.WARNING, "tidalviz.memory"):
        assert memory.limit_arenas({}) is False
    assert "arena" in caplog.text


def test_a_refused_limit_warns(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    class Refuses:
        @staticmethod
        def mallopt(*_: int) -> int:
            return 0

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", lambda _name: Refuses)
    with caplog.at_level(logging.WARNING, "tidalviz.memory"):
        assert memory.limit_arenas({}) is False
    assert "arena" in caplog.text


def test_elsewhere_it_does_nothing_quietly(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    monkeypatch.setattr(sys, "platform", "darwin")
    with caplog.at_level(logging.DEBUG, "tidalviz.memory"):
        assert memory.limit_arenas({}) is False
    assert caplog.text == ""
