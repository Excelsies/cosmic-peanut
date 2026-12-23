"""Per-transition timeline of visualizer switches, from a `tools/footprint_probe.js` dump.

All inputs are epoch milliseconds (the probe's clock). `analyze` returns one dict per
``switch_request`` mark: when each stage happened after the request; for the load, crossfade and
teardown windows, the worst gap and the missed frames of the shell's animation frames and of the
old and new plugin's draw calls; the new plugin's draw rate in 250 ms steps after ready; its
`perf` messages and canvas sizes.

Each stream is measured against its own cadence (``cadence_ms``): the shell and the outgoing
plugin over the 3 s before the request, the new plugin over its draws after ready (medians; with
fewer than 10 intervals its cadence is unknown, `missed` None and `missed_unknown` says why). A
window clips the intervals that cross its edges, and a stream that should still be drawing (the
shell; the old plugin until the crossfade ends; the new one after its first draw) is counted to the
window's end even if it never drew again. No window reaches past the next request, so one switch
is never charged with the next one's stall. ``run_settled_fps`` (median over the switches) and
``settled_vs_run`` show a plugin that is slow all the time, which its own cadence cannot.
``may_skip_frames`` names the plugins of the row that skip unchanged frames by design: a gap in
their draws need not be a stall. `click_ms` is when the new iframe received the host's click
(``click_received``).
"""

import itertools
import statistics
from collections.abc import Sequence
from typing import Any

STEADY_MS = 3000.0
# The new plugin's cadence comes from its own draws: a few of them before a stall would set it to
# the stall itself, and read "missed: 0".
MIN_NEW_INTERVALS = 10
CROSSFADE_MS = 1500.0
REMOVAL_TAIL_MS = 500.0  # teardown lasts to this long after the old iframe is removed
BUCKET_MS = 250.0
SETTLED_BUCKETS = 8  # the settled rate is the mean over the last 2 s before the next request
FLUSH_MS = 500.0  # the probe posts its stamps this often: newer ones may not be in the dump
MAY_SKIP_FRAMES = ("Bars", "Marbling")  # no draw when the picture would not change (NOTES.md)


def _first(
    events: Sequence[Sequence[Any]], name: str, after: float = float("-inf")
) -> float | None:
    for e in events:
        if e[1] == name and e[0] >= after:
            return float(e[0])
    return None


def _all(events: Sequence[Sequence[Any]], name: str) -> list[Sequence[Any]]:
    return [e for e in events if e[1] == name]


def _rel(t: float | None, t0: float) -> float | None:
    return None if t is None else t - t0


def gap_stats(
    ts: Sequence[float],
    start: float,
    end: float,
    cadence: float | None,
    drawing_until: float | None = None,
) -> dict[str, float | None] | None:
    """Longest stretch without a frame and frames missed in [start, end), from the stamps `ts`.

    With `drawing_until` the stream was expected to go on until then, so the time since its last
    stamp counts too. An interval of n cadences misses the frames due at 1 .. n-1 of them; each is
    counted in the window it was due in. None when no interval reaches into the window.
    """
    if drawing_until is not None and ts and ts[-1] < drawing_until:
        ts = [*ts, drawing_until]
    longest, missed, seen = 0.0, 0, False
    for a, b in itertools.pairwise(ts):
        clipped = min(b, end) - max(a, start)
        if clipped <= 0:
            continue
        seen, longest = True, max(longest, clipped)
        if cadence:
            due = range(1, int((b - a) / cadence + 0.5))
            missed += sum(start <= a + k * cadence < end for k in due)
    if not seen:
        return None
    return {"max_gap_ms": longest, "missed": missed if cadence else None}


def fps_buckets(draws: Sequence[float], start: float, end: float) -> list[float]:
    """Draws per second in each whole 250 ms step of [start, end)."""
    counts = [0] * max(0, int((end - start) // BUCKET_MS))
    for t in draws:
        i = int((t - start) // BUCKET_MS)
        if 0 <= i < len(counts):
            counts[i] += 1
    return [c * 1000 / BUCKET_MS for c in counts]


def settled_and_reached(fps: Sequence[float]) -> tuple[float | None, float | None]:
    """The settled rate, and the start of the first step (ms after ready) at 90 % of it or more."""
    if len(fps) < SETTLED_BUCKETS:
        return None, None
    settled = statistics.fmean(fps[-SETTLED_BUCKETS:])
    if not settled:
        return settled, None
    return settled, next(i * BUCKET_MS for i, f in enumerate(fps) if f >= 0.9 * settled)


def _intervals(ts: Sequence[float], start: float, end: float) -> list[float]:
    return [b - a for a, b in itertools.pairwise(ts) if a >= start and b <= end]


def _cadence(ts: Sequence[float], start: float, end: float, needed: int = 1) -> float | None:
    """Median interval between the stamps inside [start, end]; None with fewer than `needed`."""
    inside = _intervals(ts, start, end)
    return statistics.median(inside) if len(inside) >= needed else None


def analyze(dump: dict[str, Any]) -> list[dict[str, Any]]:
    top: list[Sequence[Any]] = dump["ev"]
    frames: list[dict[str, Any]] = sorted(
        (f for f in dump["frames"].values() if _first(f["ev"], "doc_start") is not None),
        key=lambda f: _first(f["ev"], "doc_start") or 0.0,
    )
    shell: list[float] = dump.get("raf") or []
    reqs = _all(top, "switch_request")
    switches: list[tuple[float, float, Any, dict[str, Any] | None, dict[str, Any] | None]] = []
    for i, req in enumerate(reqs):
        t0 = float(req[0])
        nxt = float(reqs[i + 1][0]) if i + 1 < len(reqs) else float("inf")
        new = next(
            (f for f in frames if t0 - 1 <= (_first(f["ev"], "doc_start") or float("-inf")) < nxt),
            None,
        )
        ready_before = [f for f in frames if (_first(f["ev"], "port_ready") or float("inf")) < t0]
        old = ready_before[-1] if ready_before else None
        switches.append((t0, nxt, req[2], old, new))

    out: list[dict[str, Any]] = []
    for t0, nxt, label, old, new in switches:
        nev = new["ev"] if new else []
        t_ready = _first(nev, "port_ready")
        t_removed = _first(top, "iframe_removed", after=t0)
        old_draws: list[float] = (old or {}).get("draws") or []
        new_draws: list[float] = (new or {}).get("draws") or []
        context_ms = [e[2]["ms"] for e in _all(nev, "getContext")]

        bounds: dict[str, tuple[float, float] | None] = dict.fromkeys(
            ("load", "crossfade", "teardown")
        )
        if t_ready is not None:
            bounds["load"] = (t0, t_ready)
            bounds["crossfade"] = (t_ready, t_ready + CROSSFADE_MS)
            if t_removed is not None:
                bounds["teardown"] = (t_ready + CROSSFADE_MS, t_removed + REMOVAL_TAIL_MS)
        horizon = min(nxt, dump["now"] - FLUSH_MS)
        cadence = {
            "shell": _cadence(shell, t0 - STEADY_MS, t0),
            "old": _cadence(old_draws, t0 - STEADY_MS, t0),
            "new": None
            if t_ready is None
            else _cadence(new_draws, t_ready, horizon, MIN_NEW_INTERVALS),
        }
        # who draws, and until when it is expected to
        old_until = horizon
        if t_ready is not None:
            old_until = min(t_ready + CROSSFADE_MS, t_removed or horizon, horizon)
        streams = {
            "shell": (shell, horizon),
            "old": (old_draws, old_until),
            "new": (new_draws, horizon),
        }
        windows: dict[str, Any] = dict.fromkeys(bounds)
        for name, b in bounds.items():
            if b is not None and new_draws:
                windows[name] = {
                    who: gap_stats(ts, b[0], min(b[1], nxt), cadence[who], until)
                    for who, (ts, until) in streams.items()
                }
                new_stats = windows[name]["new"]
                if t_ready is not None and new_stats is not None and cadence["new"] is None:
                    n = len(_intervals(new_draws, t_ready, horizon))
                    new_stats["missed_unknown"] = (
                        f"{n} intervals after ready, {MIN_NEW_INTERVALS} needed for a cadence"
                    )

        fps: list[float] = []
        if t_ready is not None and new_draws:
            fps = fps_buckets(new_draws, t_ready, horizon)
        settled, reached = settled_and_reached(fps)

        out.append(
            {
                "label": label,
                "request_epoch_ms": t0,
                "iframe_added_ms": _rel(_first(top, "iframe_added", after=t0), t0),
                "doc_start_ms": _rel(_first(nev, "doc_start"), t0),
                "load_ms": _rel(_first(nev, "load"), t0),
                "getContext_ms": _rel(_first(nev, "getContext"), t0),
                "getContext_cost_ms": sum(context_ms) if context_ms else None,
                "first_draw_ms": _rel(_first(nev, "first_draw"), t0),
                "ready_ms": _rel(t_ready, t0),
                "click_ms": _rel(_first(nev, "click_received"), t0),
                "old_removed_ms": _rel(t_removed, t0),
                "cadence_ms": cadence,
                "may_skip_frames": [n for n in str(label).split("->") if n in MAY_SKIP_FRAMES],
                "new_draws": len(new_draws),
                "windows": windows,
                "fps_250ms": fps,
                "settled_fps": settled,
                "to_90pct_ms": reached,
                "perf": [{"ms": e[0] - t0, **(e[2] or {})} for e in _all(nev, "perf")],
                "canvas_sizes": [
                    {"ms": e[0] - t0, **(e[2] or {})} for e in _all(nev, "canvas_size")
                ],
                "gl": new.get("gl") if new else None,
            }
        )
    rates = [row["settled_fps"] for row in out if row["settled_fps"]]
    run_fps = statistics.median(rates) if rates else None
    for row in out:
        settled = row["settled_fps"]
        row["run_settled_fps"] = run_fps
        row["settled_vs_run"] = None if settled is None or not run_fps else settled / run_fps
    return out


def switch_problems(transitions: Sequence[dict[str, Any]], planned: Sequence[str]) -> list[str]:
    """Why the switch data is not that of the planned run: without this, a switch that never
    happened or a plugin that never drew reads as one without stalls."""
    seen = [str(row["label"]) for row in transitions]
    if seen != list(planned):
        return [f"{len(seen)} transitions {seen} do not match the planned {list(planned)}"]
    out: list[str] = []
    for row in transitions:
        if row["ready_ms"] is None:
            out.append(f"{row['label']}: the new plugin never became ready")
        elif not row["new_draws"]:
            out.append(f"{row['label']}: the new plugin never drew")
    return out


def host_counts(host: dict[str, Any], start_ms: float, end_ms: float) -> dict[str, Any]:
    """Host-side work in [start_ms, end_ms] (epoch ms): requests by status, settings saves, clicks."""
    inside = lambda t: start_ms <= t * 1000 < end_ms  # noqa: E731
    by_status: dict[str, int] = {}
    for t, _path, status, *_ in host["requests"]:
        if inside(t):
            by_status[str(status)] = by_status.get(str(status), 0) + 1
    saves = [d for t, d in host["settings_saves"] if inside(t)]
    return {
        "requests_by_status": by_status,
        "settings_saves": {
            "n": len(saves),
            "total_ms": sum(saves) * 1000,
            "max_ms": max(saves, default=0.0) * 1000,
        },
        "click_ms_after_start": [t * 1000 - start_ms for t, _d in host["clicks"] if inside(t)],
    }


def unfired(host: dict[str, Any], ran_select: bool) -> list[str]:
    """Host-side wrappers that must have fired in this run but recorded nothing (a renamed call
    site would otherwise read as 'zero requests / zero saves')."""
    out: list[str] = []
    if not host["requests"]:
        out.append("requests")
    if ran_select and not host["settings_saves"]:
        out.append("settings_saves")
    return out
