"""The scenario table, action plans, scratch media and the action schedule for tools.footprint.

Every scenario runs with the window hidden unless the caller passes ``--allow-visible``;
``needs_visible`` marks the two whose result means nothing hidden (render pacing, per-visualizer
frame rate), and those are refused rather than run hidden.
"""

import hashlib
import json
import os
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
PERF = REPO / ".tmp" / "perf"
MUSIC = Path.home() / "Music"
AUDIO_EXTS = {".mp3", ".m4a", ".wma", ".wav", ".flac", ".ogg"}

Action = tuple[float, str, Any]  # (seconds after the window loaded, kind, argument)


@dataclass(frozen=True, slots=True)
class Scenario:
    name: str
    desc: str
    seconds: float  # sampled time after the window has loaded
    settle: float  # seconds after load excluded from the summary
    source: str | None = None
    files: Callable[[], list[Path]] | None = None
    needs_visible: bool = False
    probe: bool = False
    plan: Callable[[], list[Action]] | None = None
    segment_settle: float = 5.0
    seed: dict[str, Any] = field(default_factory=dict)  # merged into the isolated settings.json
    cgroup: bool = False  # run the app in its own cgroup so `reclaim` actions touch only it


class Schedule:
    """Actions released at their own time: `due(now)` returns those whose time has come."""

    def __init__(self, actions: Sequence[Action], origin: float) -> None:
        self._pending = sorted(actions, key=lambda a: a[0])
        self._origin = origin

    def next_time(self) -> float | None:
        return self._origin + self._pending[0][0] if self._pending else None

    def remaining(self) -> list[Action]:
        """Actions that have not run (yet)."""
        return list(self._pending)

    def due(self, now: float) -> list[Action]:
        out: list[Action] = []
        while self._pending and self._origin + self._pending[0][0] <= now:
            out.append(self._pending.pop(0))
        return out


def min_seconds(plan: Sequence[Action]) -> float:
    """How long (after the window loaded) a run must last for every planned action to run."""
    return max((a[0] for a in plan), default=0.0)


def without_kinds(plan: Sequence[Action], kinds: set[str]) -> list[Action]:
    return [a for a in plan if a[1] not in kinds]


def viz_names() -> list[str]:
    """Card names in the order the shell lists (and `n` steps through) them."""
    out: list[str] = []
    for d in ("builtin", "cosmic-peanut", "template"):
        manifest = json.loads((REPO / "plugins" / d / "tidalviz.json").read_text())
        out += [v["name"] for v in manifest["visualizers"]]
    return out


def one_mp3() -> list[Path]:
    for p in sorted(MUSIC.rglob("*.mp3")):
        if 6_000_000 <= p.stat().st_size <= 12_000_000:
            return [p]
    raise RuntimeError("no MP3 of 6-12 MB under ~/Music")


def long_playlist() -> list[Path]:
    out, total = [], 0
    for p in sorted(MUSIC.rglob("*.mp3")):
        if p.stat().st_size >= 6_000_000:
            out.append(p)
            total += p.stat().st_size
            if total >= 60_000_000:
                return out
    raise RuntimeError("not enough MP3 material under ~/Music")


def scratch_media() -> list[Path]:
    """Three real MP3s copied under .tmp/perf/media (the originals stay untouched)."""
    d = PERF / "media"
    d.mkdir(parents=True, exist_ok=True)
    src = [p for p in sorted(MUSIC.rglob("*.mp3")) if p.stat().st_size >= 6_000_000][:3]
    for p in src:
        if not (d / p.name).exists():
            shutil.copyfile(p, d / p.name)
    return [d / p.name for p in src]


def scratch_queue(music: Path | None = None, dest: Path | None = None) -> list[Path]:
    """A folder of symlinks to every audio file under `music` (what a loaded library costs).

    Idempotent: a link is named by a hash of its target, so a changed library keeps the other
    links' names; links to files that are gone (broken) or no longer wanted are removed."""
    music = music or MUSIC
    dest = dest or PERF / "media-queue"
    dest.mkdir(parents=True, exist_ok=True)
    wanted: dict[str, str] = {}
    for p in sorted(music.rglob("*")):
        if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
            wanted[hashlib.sha1(str(p).encode()).hexdigest()[:16] + p.suffix.lower()] = str(p)
    for link in dest.iterdir():
        if link.name not in wanted or (
            link.is_symlink() and os.readlink(link) != wanted[link.name]
        ):
            link.unlink()
    for name, target in wanted.items():
        link = dest / name
        if not link.is_symlink():
            link.symlink_to(target)
    return [dest]


def whole_library() -> list[Path]:
    return [MUSIC]


def cycle_plan(dwell: float, passes: int, finish_on: str | None) -> list[Action]:
    names = viz_names()
    plan: list[Action] = []
    t = 12.0
    seq = [n for _ in range(passes) for n in names] + ([finish_on] if finish_on else [])
    for name in seq:
        plan += [(t, "open", None), (t + 0.3, "select", name), (t + 0.8, "close", None)]
        plan.append((t + 0.9, "segment", name))
        t += dwell
    plan.append((t, "segment", "end"))
    return plan


def switch_plan(dwell: float) -> list[Action]:
    """Press `n` once per transition around the whole list and back to the first."""
    plan: list[Action] = []
    t = 15.0
    names = viz_names()
    for i in range(len(names)):
        plan.append((t, "next", f"{names[i]}->{names[(i + 1) % len(names)]}"))
        t += dwell
    plan.append((t, "segment", "end"))
    return plan


def reclaim_plan() -> list[Action]:
    """Steady state, one reclaim of our cgroup (everything it can give), then 80 s of watching."""
    return [
        (20.0, "segment", "before"),
        (55.0, "zeroscan", None),  # all-zero present anonymous pages, before the reclaim
        (60.0, "reclaim", "1G"),
        (62.0, "segment", "after"),
        (100.0, "segment", "later"),
        (140.0, "segment", "end"),
    ]


def scenarios() -> dict[str, Scenario]:
    n = len(viz_names())
    s = [
        Scenario("idle", "default source, Bars", 60, 15),
        Scenario("capture", "synthetic:demo, Bars", 120, 20, source="synthetic:demo"),
        Scenario("player", "one MP3 through the player", 120, 20, "player", one_mp3),
        Scenario("player-queue", "~/Music queued (1,106 tracks)", 120, 30, "player", whole_library),
        Scenario("hidden", "one MP3, hidden", 60, 15, "player", one_mp3),
        Scenario("hidden-idle", "synthetic:silence, hidden", 60, 15, "synthetic:silence"),
        Scenario("hidden-player", "three scratch MP3s, hidden", 60, 15, "player", scratch_media),
        Scenario(
            "hidden-queue", "all of ~/Music via symlinks, hidden", 90, 40, "player", scratch_queue
        ),
        Scenario("hidden-long", "10 minutes, three scratch MP3s", 600, 60, "player", scratch_media),
        Scenario("hidden-capture", "synthetic:demo, hidden", 60, 15, "synthetic:demo"),
        Scenario(
            "hidden-reclaim",
            "capture, then ask the kernel to reclaim our cgroup, then watch it",
            142,
            15,
            "synthetic:demo",
            plan=reclaim_plan,
            segment_settle=3.0,
            cgroup=True,
        ),
        Scenario(
            "viz-all",
            "every visualizer 20 s on synthetic:demo",
            12 + 20 * (n + 1) + 5,
            10,
            "synthetic:demo",
            needs_visible=True,
            plan=lambda: cycle_plan(20.0, 1, "Bars"),
        ),
        Scenario(
            "churn",
            "three passes over every visualizer, then Bars",
            12 + 6 * (3 * n + 1) + 25,
            10,
            "synthetic:demo",
            plan=lambda: cycle_plan(6.0, 3, "Bars"),
            segment_settle=2.0,
        ),
        Scenario("long", "15 minutes of the player (a few MP3s)", 900, 60, "player", long_playlist),
        Scenario(
            "startup",
            "launch to first frame, Bars on synthetic:demo",
            25,
            10,
            "synthetic:demo",
            probe=True,
        ),
        Scenario(
            "startup-player",
            "launch to first sound with one MP3",
            25,
            10,
            "player",
            one_mp3,
            probe=True,
        ),
        Scenario(
            "switch",
            "every adjacent switch (key n) with the probe",
            15 + 9 * n + 5,
            10,
            "synthetic:demo",
            needs_visible=True,
            probe=True,
            plan=lambda: switch_plan(9.0),
        ),
    ]
    return {x.name: x for x in s}
