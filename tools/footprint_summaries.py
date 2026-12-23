"""Summaries of raw snapshots for a run's artifact (GPU memory, per-thread CPU, smaps classes, segments)."""

import itertools
from collections.abc import Mapping, Sequence
from typing import Any

from tools import footprint_proc as fp
from tools.footprint_report import MB, summarize


def gpu_summary(
    gpu: Sequence[Mapping[str, Any]], tree: Sequence[int], settle: float
) -> dict[str, float] | None:
    """App GPU memory (MB, nvidia-smi pmon framebuffer) averaged over the window; None without data."""
    vals = [
        sum(mb for p, mb in g["mb"].items() if int(p) in tree)
        for g in gpu
        if g["t"] >= settle and g["mb"]
    ]
    if not vals:
        return None
    return {"mean": sum(vals) / len(vals), "max": float(max(vals))}


def thread_cpu_pct(
    threads: Sequence[Mapping[str, Any]], settle: float, hz: int
) -> tuple[dict[str, float], list[str]]:
    """CPU % of one core per thread name over the window, and the names counted only partially.

    A thread counts from its first sighting to its last, so one started after the window began (or
    gone before it ended) is listed as partial rather than silently counted as zero."""
    snaps = [x for x in threads if x["t"] >= settle]
    if len(snaps) < 2:
        return {}, []
    start, end = snaps[0]["t"], snaps[-1]["t"]
    span = end - start
    seen: dict[int, list[Any]] = {}  # tid -> [name, t_first, ticks_first, t_last, ticks_last]
    for snap in snaps:
        for tid, (name, ticks) in snap["ticks"].items():
            row = seen.setdefault(int(tid), [name, snap["t"], ticks, snap["t"], ticks])
            row[3], row[4] = snap["t"], ticks
    out: dict[str, float] = {}
    partial: set[str] = set()
    for name, t0, k0, t1, k1 in seen.values():
        out[name] = out.get(name, 0.0) + 100 * (k1 - k0) / hz / span
        if t0 > start or t1 < end:
            partial.add(name)
    ordered = dict(sorted(((k, round(v, 3)) for k, v in out.items()), key=lambda kv: -kv[1]))
    return ordered, sorted(partial)


def class_summary(
    classes: Sequence[Mapping[str, Any]], settle: float
) -> dict[str, dict[str, float]]:
    """Mean PSS (MB) per mapping class per role over the smaps snapshots after settle."""
    latest: dict[tuple[float, int], Mapping[str, Any]] = {}
    for c in classes:
        if c["t"] >= settle:
            latest[(c["t"], c["pid"])] = c  # one entry per (time, pid): a repeat snapshot replaces
    by_t: dict[float, dict[str, dict[str, int]]] = {}
    for (t, _pid), c in latest.items():
        role = by_t.setdefault(t, {}).setdefault(c["role"], {})
        for k, v in c["classes"].items():
            role[k] = role.get(k, 0) + v
    acc: dict[str, dict[str, list[float]]] = {}
    for roles in by_t.values():
        for role, cl in roles.items():
            for k, v in cl.items():
                acc.setdefault(role, {}).setdefault(k, []).append(v / MB)
    return {r: {k: sum(v) / len(v) for k, v in cl.items()} for r, cl in acc.items()}


def segment_summaries(
    samples: Sequence[fp.Sample], events: Sequence[Mapping[str, Any]], settle: float, hz: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(summaries, dropped): one summary per marked segment; a segment that has no samples after
    its settle time is listed in `dropped` with the reason, never skipped silently."""
    segs = [e for e in events if e["label"] == "segment"]
    out: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for a, b in itertools.pairwise(segs):
        try:
            s = summarize(samples, a["t"] + settle, hz, until=b["t"])
        except ValueError as e:
            dropped.append({"name": a["arg"], "start": a["t"], "end": b["t"], "reason": str(e)})
            continue
        out.append(
            {
                "name": a["arg"],
                "start": a["t"],
                "end": b["t"],
                "pss_mb_total": s["pss_mb"]["total"]["mean"],
                "anon_mb_total": s["anon_mb"]["total"]["mean"],
                "anon_net_mb_total": s["anon_net_mb"]["total"]["mean"],
                "lazyfree_mb_total": s["lazyfree_mb"]["total"]["mean"],
                "swap_mb_total": s["swap_mb_total"]["mean"],
                "rss_mb_total": s["rss_mb_total"]["mean"],
                "pss_mb_by_role": {r: v["mean"] for r, v in s["pss_mb"]["by_role"].items()},
                "cpu_pct": s["cpu_pct"],
            }
        )
    return out, dropped
