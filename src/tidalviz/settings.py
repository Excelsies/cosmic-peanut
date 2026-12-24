"""User settings persisted as JSON in the app support dir (docs/protocols.md §4 `settings`)."""

import copy
import json
import os
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

from tidalviz.plugins.store import atomic_write_json
from tidalviz.settings_writer import LatestWriter, Write

QUALITY_MODES = ("auto", "high", "balanced", "battery")
VISUAL_OPACITY_MIN = 0.1  # same floor as web/shell/validate.js
UNLOAD_HIDDEN_MAX_S = 86_400  # same ceiling as web/shell/validate.js

DEFAULTS: dict[str, Any] = {
    "quality": "auto",
    "reduceFlashing": True,
    "autoCycleSeconds": 0,
    "unloadHiddenSeconds": 300,  # hidden this long, the visualizer is unloaded; 0 = never
    "hudVisible": False,
    "photosensitivityNoticeSeen": False,
    "active": None,
    "source": "system",
    "params": {},
    "window": None,
    "transparent": True,  # show the desktop behind the visual
    "backgroundOpacity": 0,  # backdrop alpha while transparent
    "visualOpacity": 1.0,  # visual opacity while transparent
    "borderless": True,  # no title bar or window chrome
    "onTop": True,  # float above other apps
}


def _is_bool(v: Any) -> bool:
    return isinstance(v, bool)


def _is_fraction(low: float) -> Callable[[Any], bool]:
    return lambda v: isinstance(v, int | float) and not isinstance(v, bool) and low <= v <= 1


def _is_window(v: Any) -> bool:
    if v is None:
        return True
    if not isinstance(v, dict):
        return False
    w = cast(dict[str, Any], v)
    return all(type(w.get(k)) is int for k in ("x", "y", "width", "height"))


# Keys the shell or host may set, each with its validator. `params` has its own setter.
_VALID: dict[str, Callable[[Any], bool]] = {
    "quality": lambda v: v in QUALITY_MODES,
    "reduceFlashing": _is_bool,
    "autoCycleSeconds": lambda v: type(v) is int and 0 <= v <= 3600,
    "unloadHiddenSeconds": lambda v: type(v) is int and 0 <= v <= UNLOAD_HIDDEN_MAX_S,
    "hudVisible": _is_bool,
    "photosensitivityNoticeSeen": _is_bool,
    "active": lambda v: v is None or (isinstance(v, str) and 0 < len(v) <= 200),
    "source": lambda v: isinstance(v, str) and 0 < len(v) <= 200,
    "window": _is_window,
    "transparent": _is_bool,
    "backgroundOpacity": _is_fraction(0),
    "visualOpacity": _is_fraction(VISUAL_OPACITY_MIN),
    "borderless": _is_bool,
    "onTop": _is_bool,
}


class Settings:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = copy.deepcopy(DEFAULTS)
        self._writer: LatestWriter | None = None
        try:
            loaded: Any = json.loads(path.read_text())
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            os.replace(path, path.with_name(f"{path.name}.corrupt-{int(time.time() * 1000)}"))
            return
        if not isinstance(loaded, dict):
            return
        doc = cast(dict[str, Any], loaded)
        self._apply(doc)
        params = doc.get("params")
        if isinstance(params, dict):
            items = cast(dict[Any, Any], params).items()
            self.data["params"] = {
                k: v for k, v in items if isinstance(k, str) and isinstance(v, dict)
            }

    def _apply(self, partial: Mapping[str, Any]) -> dict[str, Any]:
        changed: dict[str, Any] = {}
        for key, value in partial.items():
            valid = _VALID.get(key)
            if valid is not None and valid(value) and self.data[key] != value:
                self.data[key] = value
                changed[key] = value
        return changed

    def update(self, partial: Mapping[str, Any]) -> dict[str, Any]:
        """Apply the valid, known keys; persist; return what actually changed."""
        changed = self._apply(partial)
        if changed:
            self.save()
        return changed

    def params_for(self, key: str) -> dict[str, Any]:
        return dict(self.data["params"].get(key, {}))

    def set_params(self, key: str, values: Mapping[str, Any]) -> None:
        self.data["params"][key] = dict(values)
        self.save()

    def enable_background_writes(self, write: Write | None = None) -> None:
        """Move disk writes to one worker thread (the running host opts in; `write` is a test
        seam, default `atomic_write_json`). Memory stays synchronous; `close` flushes."""
        if self._writer is None:
            self._writer = LatestWriter(self.path, lambda: write or atomic_write_json)

    def close(self, timeout: float = 5.0) -> None:
        """Flush any background write (bounded wait); later saves are synchronous again."""
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.close(timeout)

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait for the pending and in-flight write to land; the writer stays on. True when
        there is nothing outstanding (always, without background writes)."""
        writer = self._writer
        return True if writer is None else writer.flush(timeout)

    def save(self) -> None:
        writer = self._writer
        if writer is not None and writer.submit(copy.deepcopy(self.data)):
            return  # snapshot taken here, written elsewhere
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.path, self.data)
