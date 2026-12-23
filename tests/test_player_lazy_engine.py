"""GStreamer is loaded when the player is first used, not at start (every other source never pays)."""

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tidalviz import player as player_pkg


def has_gstreamer() -> bool:
    return player_pkg.engine_available()


needs_gst = pytest.mark.skipif(
    not has_gstreamer(), reason="GStreamer (the gtk extra) not installed"
)


def run(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-c", textwrap.dedent(script), *args],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )


@needs_gst
def test_asking_whether_the_player_is_available_does_not_import_gstreamer():
    out = run(
        """
        import sys
        from tidalviz.capture import player_available
        assert player_available() is True
        loaded = [m for m in ("gi.repository.Gst", "gi.repository.GstApp", "tidalviz.player.engine")
                  if m in sys.modules]
        print("loaded:", loaded)
        """
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "loaded: []"


@needs_gst
def test_starting_the_host_with_a_non_player_source_does_not_import_gstreamer(tmp_path: Path):
    out = run(
        """
        import asyncio, sys
        from pathlib import Path
        from tidalviz.host import Host

        class Window:
            def __getattr__(self, name):
                return lambda *a, **k: None
            def refresh_hz(self): return 60.0

        async def main():
            root = Path(sys.argv[1])
            repo = Path(sys.argv[2])
            h = Host(root=root, builtin_dirs=[repo / "plugins" / "builtin"],
                     source_id="synthetic:silence", window=Window())
            await h.start()
            hello = h.hello([])
            assert any(s["id"] == "player" for s in hello["sources"]), "Files must still be listed"
            await h.stop()

        asyncio.run(main())
        print("loaded:", [m for m in ("gi.repository.Gst", "gi.repository.GstApp",
                                      "tidalviz.player.engine") if m in sys.modules])
        """,
        str(tmp_path),
        str(Path(__file__).resolve().parent.parent),
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().endswith("loaded: []")


@needs_gst
def test_the_first_use_of_the_player_source_loads_the_engine(tmp_path: Path):
    out = run(
        """
        import sys
        from pathlib import Path
        from tidalviz.capture import load_player, player_source
        assert "gi.repository.Gst" not in sys.modules
        load_player()
        assert "gi.repository.Gst" in sys.modules
        src = player_source(Path(sys.argv[1]))
        print("source:", type(src).__name__)
        """,
        str(tmp_path),
    )
    assert out.returncode == 0, out.stderr
    assert "source: PlayerSource" in out.stdout


def test_a_player_that_cannot_load_fails_with_the_reason_not_silently(
    monkeypatch: pytest.MonkeyPatch,
):
    import importlib

    def boom(name: str, *a: object, **k: object):
        raise ImportError("libgstreamer-1.0.so.0: cannot open shared object file")

    monkeypatch.setattr(player_pkg, "_typelib_problem", lambda: None)  # the typelibs look fine
    monkeypatch.setattr(importlib, "import_module", boom)
    player_pkg._engine_problem.cache_clear()
    try:
        with pytest.raises(ValueError, match=r"needs GStreamer.*libgstreamer"):
            player_pkg.load_engine()
        with pytest.raises(ValueError, match="needs GStreamer"):
            player_pkg.create_source(Path("/nonexistent"))
    finally:
        player_pkg._engine_problem.cache_clear()


def test_without_the_typelibs_the_player_is_not_available_and_says_why(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(player_pkg, "_typelib_problem", lambda: "typelib GstApp-1.0 not found")
    player_pkg._engine_problem.cache_clear()
    try:
        assert player_pkg.engine_available() is False
        with pytest.raises(ValueError, match="GstApp"):
            player_pkg.load_engine()
    finally:
        player_pkg._engine_problem.cache_clear()
