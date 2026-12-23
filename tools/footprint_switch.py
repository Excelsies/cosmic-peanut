"""Per-transition timeline of visualizer switches, from a `tools/footprint_probe.js` dump.

All inputs are epoch milliseconds (the probe's clock). `analyze` returns one dict per
``switch_request`` mark: when each stage happened after the request, the rAF gaps of the old and
new iframe in the windows that matter, the new plugin's `perf` messages and canvas sizes.
"""

import itertools
from collections.abc import Sequence
from typing import Any

GAP_MS = 25.0
LIFT_MS = 20.0
CROSSFADE_MS = 1500.0


def gaps(ts: Sequence[float], start: float, end: float) -> dict[str, float]:
    """Largest gap, summed gaps over 25 ms, and their count, between rAF stamps inside [start, end]."""
    inside = [t for t in ts if start <= t <= end]
    over = [b - a for a, b in itertools.pairwise(inside) if b - a > GAP_MS]
    return {
        "max_gap_ms": max((b - a for a, b in itertools.pairwise(inside)), default=0.0),
        "sum_over_25_ms": sum(over),
        "n_over_25": len(over),
    }


def _first(
    events: Sequence[Sequence[Any]], name: str, after: float = float("-inf")
) -> float | None:
    for e in events:
        if e[1] == name and e[0] >= after:
            return float(e[0])
    return None


def _all(events: Sequence[Sequence[Any]], name: str) -> list[Sequence[Any]]:
    return [e for e in events if e[1] == name]


def throttle_lift(raf: Sequence[float], after: float) -> float | None:
    """Time of the frame that completes the first three consecutive rAF intervals under 20 ms."""
    run = 0
    prev: float | None = None
    for t in raf:
        if t < after:
            continue
        if prev is not None:
            run = run + 1 if t - prev < LIFT_MS else 0
            if run >= 3:
                return t
        prev = t
    return None


def _win(
    nxt: float, frame: dict[str, Any] | None, a: float | None, b: float | None
) -> dict[str, float] | None:
    if frame is None or a is None or b is None:
        return None
    return gaps(frame["raf"], a, min(b, nxt))


def _rel(t: float | None, t0: float) -> float | None:
    return None if t is None else t - t0


def analyze(dump: dict[str, Any]) -> list[dict[str, Any]]:
    top: list[Sequence[Any]] = dump["ev"]
    frames: list[dict[str, Any]] = sorted(
        (f for f in dump["frames"].values() if _first(f["ev"], "doc_start") is not None),
        key=lambda f: _first(f["ev"], "doc_start") or 0.0,
    )
    top_raf: list[float] = dump.get("raf") or []
    reqs = _all(top, "switch_request")
    out: list[dict[str, Any]] = []
    for i, req in enumerate(reqs):
        t0 = float(req[0])
        nxt = float(reqs[i + 1][0]) if i + 1 < len(reqs) else float("inf")
        new = next(
            (f for f in frames if t0 - 1 <= (_first(f["ev"], "doc_start") or float("-inf")) < nxt),
            None,
        )
        ready_before = [f for f in frames if (_first(f["ev"], "port_ready") or float("inf")) < t0]
        old = ready_before[-1] if ready_before else None
        nev = new["ev"] if new else []
        t_ready = _first(nev, "port_ready")
        t_removed = _first(top, "iframe_removed", after=t0)
        t_click = _first(nev, "click_received")
        t_lift = throttle_lift(new["raf"], t0) if new else None

        ready = t_ready if t_ready is not None else t0
        out.append(
            {
                "label": req[2],
                "request_epoch_ms": t0,
                "iframe_added_ms": _rel(_first(top, "iframe_added", after=t0), t0),
                "load_ms": _rel(_first(nev, "load"), t0),
                "getContext_ms": _rel(_first(nev, "getContext"), t0),
                "first_draw_ms": _rel(_first(nev, "first_draw"), t0),
                "ready_ms": _rel(t_ready, t0),
                "click_ms": _rel(t_click, t0),
                "throttle_lifted_ms": _rel(t_lift, t0),
                "old_removed_ms": _rel(t_removed, t0),
                "windows": {
                    "request_to_ready_old": _win(nxt, old, t0, t_ready if t_ready else nxt),
                    "ready_to_plus_1500_old": _win(nxt, old, ready, ready + CROSSFADE_MS),
                    "ready_to_plus_1500_new": _win(nxt, new, ready, ready + CROSSFADE_MS),
                    "removal_pm_300_new": _win(
                        nxt,
                        new,
                        None if t_removed is None else t_removed - 300,
                        None if t_removed is None else t_removed + 300,
                    ),
                    "removal_pm_300_top": _win(
                        nxt,
                        {"raf": top_raf} if top_raf else None,
                        None if t_removed is None else t_removed - 300,
                        None if t_removed is None else t_removed + 300,
                    ),
                    "next_5s_new": _win(
                        nxt, new, t_removed, None if t_removed is None else t_removed + 5000
                    ),
                },
                "perf": [{"ms": e[0] - t0, **(e[2] or {})} for e in _all(nev, "perf")],
                "canvas_sizes": [
                    {"ms": e[0] - t0, **(e[2] or {})} for e in _all(nev, "canvas_size")
                ],
                "gl": new.get("gl") if new else None,
            }
        )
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
