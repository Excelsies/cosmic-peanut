"""Local-file music player: queue, library scan, GStreamer source (docs/protocols.md §2, §4).

GStreamer and PyGObject exist only with the `gtk` extra on Linux. Nothing here imports them
except `engine.py`, and this package never imports that at import time: `engine_available()`
looks only for the introspection data, `load_engine()` imports it on first use, and
`create_source()` is the one way in for the rest of the app.
"""

import functools
import importlib
from pathlib import Path

from tidalviz.capture.base import AudioSource

STORE_NAME = "player.json"


_TYPELIBS = ("Gst", "GstApp", "GstPbutils")


@functools.cache
def _typelib_problem() -> str | None:
    """Why GStreamer's introspection data is missing, or None when it is all there.

    Asked without importing or initialising GStreamer: PyGObject only lists the installed typelib
    versions, so a host that never plays a file does not pay for the library."""
    try:
        import gi  # type: ignore[import-not-found]
    except ImportError as e:
        return f"{type(e).__name__}: {e}"
    repo = gi.Repository.get_default()  # type: ignore[attr-defined]
    for namespace in _TYPELIBS:
        if "1.0" not in repo.enumerate_versions(namespace):  # pyright: ignore[reportUnknownMemberType]
            return f"typelib {namespace}-1.0 not found"
    return None


@functools.cache
def _engine_problem() -> str | None:
    """Why the GStreamer engine cannot be imported, or None when it can (imports it, once)."""
    problem = _typelib_problem()
    if problem is not None:
        return problem
    try:
        importlib.import_module("tidalviz.player.engine")
    except (ImportError, ValueError) as e:  # ValueError: gi.require_version found no typelib
        return f"{type(e).__name__}: {e}"
    return None


def engine_available() -> bool:
    """Whether the player can run here. Cheap: it does not import GStreamer (see `load_engine`)."""
    return _typelib_problem() is None


def load_engine() -> None:
    """Import and initialise GStreamer (once; slow, so call it off the event loop). ValueError, with
    the reason, when it cannot be loaded."""
    problem = _engine_problem()
    if problem is not None:
        raise ValueError(f"the file player needs GStreamer ({problem})")


def create_source(root: Path) -> AudioSource:
    """The `player` source, keeping its queue in ``root``. ValueError when GStreamer is missing."""
    load_engine()
    from tidalviz.player.source import PlayerSource

    return PlayerSource(root / STORE_NAME)
