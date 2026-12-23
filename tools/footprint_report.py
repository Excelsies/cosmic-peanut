"""Summaries of a footprint run, flat metric names, compare and spread (no /proc access here).

The headline metric is ``anon_mb.total.mean``: Pss_Anon + SwapPss, the memory the app owns.
Resident PSS and USS are *not* stable on a machine that reclaims or swaps (clean file pages are
dropped within seconds and anonymous pages are swapped to zram): identical code spread 80-120 %
there. ``file_mb`` (Pss_File) and ``shmem_mb`` (Pss_Shmem, shm and dmabuf memory) are reported
beside it. Because ``anon`` includes SwapPss (swapped shmem is counted in anon), the identity is
``anon + file + shmem = pss + swap`` (= ``footprint_mb``); with no swap it is exactly ``pss``.
"""

import json
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools import footprint_proc as fp

MB = 1024 * 1024
SCHEMA = 3  # artifact layout; 3 changed `transitions` (draw-based windows), nothing summarized
COMPARABLE_SCHEMAS = (2, SCHEMA)  # older ones lack fields the checks below rely on


def _stats(xs: Sequence[float]) -> dict[str, float]:
    return {
        "mean": statistics.fmean(xs),
        "median": statistics.median(xs),
        "min": min(xs),
        "max": max(xs),
    }


def _mb(xs: Sequence[int]) -> list[float]:
    return [x / MB for x in xs]


def _keys(samples: Sequence[fp.Sample]) -> dict[int, str]:
    """pid -> 'role' for the first process of a role (by pid), 'role#2' for the next, ..."""
    roles: dict[int, str] = {}
    for s in samples:
        for pid, p in s.procs.items():
            roles.setdefault(pid, p.role)
    seen: dict[str, int] = {}
    out: dict[int, str] = {}
    for pid in sorted(roles):
        n = seen[roles[pid]] = seen.get(roles[pid], 0) + 1
        out[pid] = roles[pid] if n == 1 else f"{roles[pid]}#{n}"
    return out


def _per_pid(samples: Sequence[fp.Sample], pid: int, attr: str) -> list[float]:
    return [float(getattr(s.procs[pid], attr)) for s in samples if pid in s.procs]


def summarize(
    samples: Sequence[fp.Sample], settle_s: float, hz: int, until: float | None = None
) -> dict[str, Any]:
    """Steady-state numbers over the samples from `settle_s` to `until` (default: the end).

    PSS (megabytes) is the headline: RSS counts a shared page in every process that maps it.
    CPU is percent of one core over the window; growth is the least-squares slope per minute.
    """
    win = [s for s in samples if s.t >= settle_s and (until is None or s.t <= until)]
    if len(win) < 1:
        raise ValueError(f"no samples at or after {settle_s} s")
    ts = [s.t for s in win]
    seconds = ts[-1] - ts[0]
    keys = _keys(win)
    base_roles = sorted({p.role for s in win for p in s.procs.values()})

    total = _mb(fp.series(win, "pss"))
    foot_total = _mb(
        [a + b for a, b in zip(fp.series(win, "pss"), fp.series(win, "swap"), strict=True)]
    )
    anon = [a + b for a, b in zip(fp.series(win, "pss_anon"), fp.series(win, "swap"), strict=True)]
    anon_role = {
        r: [
            a + b
            for a, b in zip(
                fp.series(win, "pss_anon", role=r), fp.series(win, "swap", role=r), strict=True
            )
        ]
        for r in base_roles
    }
    foot_role = {
        r: _mb(
            [
                a + b
                for a, b in zip(
                    fp.series(win, "pss", role=r), fp.series(win, "swap", role=r), strict=True
                )
            ]
        )
        for r in base_roles
    }
    by_role = {r: _mb(fp.series(win, "pss", role=r)) for r in base_roles}
    cpu_s = fp.cpu_over(win, win[0].t, hz)
    pct = {r: (100 * c / seconds if seconds > 0 else 0.0) for r, c in cpu_s.items()}
    pct["total"] = sum(pct.values())

    processes: dict[str, Any] = {}
    for pid, key in keys.items():
        only = [s for s in win if pid in s.procs]
        own = fp.cpu_over(only, only[0].t, hz)
        span = only[-1].t - only[0].t
        processes[key] = {
            "pid": float(pid),
            "pss_mb": _stats(_mb([int(v) for v in _per_pid(win, pid, "pss")])),
            "footprint_mb": _stats(
                _mb(
                    [
                        int(a) + int(b)
                        for a, b in zip(
                            _per_pid(win, pid, "pss"), _per_pid(win, pid, "swap"), strict=True
                        )
                    ]
                )
            ),
            "uss_mb": _stats(_mb([int(v) for v in _per_pid(win, pid, "uss")])),
            "rss_mb": _stats(_mb([int(v) for v in _per_pid(win, pid, "rss")])),
            "threads": statistics.fmean(_per_pid(win, pid, "threads")),
            "cpu_pct": 100 * sum(own.values()) / span if span > 0 else 0.0,
        }
    whole = _mb(
        [a + b for a, b in zip(fp.series(samples, "pss"), fp.series(samples, "swap"), strict=True)]
    )
    peak = max(range(len(whole)), key=lambda i: whole[i])
    shmem = _mb(fp.series(win, "pss_shmem"))
    net = [a - b for a, b in zip(anon, fp.series(win, "lazyfree"), strict=True)]
    net_role = {
        r: [a - b for a, b in zip(anon_role[r], fp.series(win, "lazyfree", role=r), strict=True)]
        for r in base_roles
    }
    return {
        "run_peak_footprint_mb": whole[peak],
        "run_peak_pss_mb": _mb(fp.series(samples, "pss"))[peak],
        "run_peak_t": samples[peak].t,
        "window": {"start": ts[0], "end": ts[-1], "seconds": seconds, "samples": float(len(win))},
        "pss_mb": {
            "total": _stats(total),
            "by_role": {r: _stats(v) for r, v in by_role.items()},
        },
        "footprint_mb": {
            "total": _stats(foot_total),
            "by_role": {r: _stats(v) for r, v in foot_role.items()},
        },
        "anon_mb": {
            "total": _stats(_mb(anon)),
            "by_role": {r: _stats(_mb(v)) for r, v in anon_role.items()},
        },
        "lazyfree_mb": {
            "total": _stats(_mb(fp.series(win, "lazyfree"))),
            "by_role": {r: _stats(_mb(fp.series(win, "lazyfree", role=r))) for r in base_roles},
        },
        "anon_net_mb": {  # anon minus MADV_FREE pages the kernel may take back without swapping
            "total": _stats(_mb(net)),
            "by_role": {r: _stats(_mb(v)) for r, v in net_role.items()},
        },
        "file_mb": {
            "total": _stats(_mb(fp.series(win, "pss_file"))),
            "by_role": {r: _stats(_mb(fp.series(win, "pss_file", role=r))) for r in base_roles},
        },
        "shmem_mb": {
            "total": _stats(shmem),
            "by_role": {r: _stats(_mb(fp.series(win, "pss_shmem", role=r))) for r in base_roles},
        },
        "swap_mb_total": _stats(_mb(fp.series(win, "swap"))),
        "rss_mb_total": _stats(_mb(fp.series(win, "rss"))),
        "uss_mb_total": _stats(_mb(fp.series(win, "uss"))),
        "threads_total": statistics.fmean(fp.series(win, "threads")),
        "cpu_pct": pct,
        "growth_mb_per_min": {
            "total": fp.slope_per_min(ts, total),
            **{r: fp.slope_per_min(ts, v) for r, v in by_role.items()},
        },
        "processes": processes,
    }


def flatten(obj: Mapping[str, Any], prefix: str = "") -> dict[str, float]:
    """Dotted names for every numeric leaf (lists and strings are skipped)."""
    out: dict[str, float] = {}
    for k, v in obj.items():
        name = f"{prefix}{k}"
        if isinstance(v, Mapping):
            out.update(flatten(v, name + "."))  # pyright: ignore[reportUnknownArgumentType]
        elif isinstance(v, int | float) and not isinstance(v, bool):
            out[name] = float(v)
    return out


class ArtifactError(ValueError):
    """An artifact that must not be used for a comparison (failed, partial or disturbed run)."""


def validate_artifact(doc: Mapping[str, Any], name: str = "artifact") -> None:
    if doc.get("schema") not in COMPARABLE_SCHEMAS:
        raise ArtifactError(
            f"{name}: schema {doc.get('schema')!r}, need one of {COMPARABLE_SCHEMAS} (re-run it)"
        )
    if not doc.get("read"):
        raise ArtifactError(f"{name}: no `read` field (sampling failures not recorded)")
    if doc.get("error"):
        raise ArtifactError(f"{name}: run failed (error: {doc['error']})")
    if doc.get("summary_error"):
        raise ArtifactError(f"{name}: no usable summary (summary_error: {doc['summary_error']})")
    if doc.get("leftover_pids"):
        raise ArtifactError(
            f"{name}: processes survived the stop (leftover {doc['leftover_pids']})"
        )
    if doc.get("undisturbed") is False:
        raise ArtifactError(
            f"{name}: the display was disturbed during the run (undisturbed: false)"
        )
    if not doc.get("summary"):
        raise ArtifactError(f"{name}: no summary")


def load_flat(path: Path) -> dict[str, float]:
    """The comparable metrics of a valid artifact. Pids and per-index roles ('web#2') are left out:
    they say nothing about the app and differ between runs."""
    doc = json.loads(path.read_text())
    validate_artifact(doc, path.name)
    flat = flatten(doc["summary"])
    return {k: v for k, v in flat.items() if not k.endswith(".pid") and "#" not in k}


def load_set(paths: Sequence[Path]) -> list[dict[str, float]]:
    """Flat metrics of every artifact; all must be valid and from one scenario."""
    scenarios = {json.loads(p.read_text()).get("scenario") for p in paths}
    flats = [load_flat(p) for p in paths]  # validates each (and names the bad one)
    if len(scenarios) > 1:
        raise ArtifactError(f"set mixes scenarios: {sorted(map(str, scenarios))}")
    return flats


def _scenario(path: Path) -> object:
    return json.loads(path.read_text()).get("scenario")


def _regime(path: Path) -> str:
    r = ((json.loads(path.read_text()).get("machine") or {}).get("memory") or {}).get("swapping")
    return "unknown" if r is None else ("swapping" if r else "quiet")


def load_warning(path: Path) -> str:
    """A caution for CPU and timing numbers taken on a loaded machine ('' when it was quiet)."""
    m = json.loads(path.read_text()).get("machine") or {}
    load = (m.get("before") or {}).get("loadavg")
    cpus = m.get("cpus") or 0
    out: list[str] = []
    if load and cpus and load[0] > 0.25 * cpus:
        out.append(
            f"{path.name}: load average {load[0]:.1f} on {cpus} CPUs at start; "
            "CPU and timing figures are not a baseline"
        )
    if _regime(path) == "swapping":
        out.append(
            f"{path.name}: the machine was swapping during the run; resident and anon figures are "
            "not at-rest figures"
        )
    return "; ".join(out)


# ---- compare ----------------------------------------------------------------------------------

Tolerance = tuple[str, float]  # ("pct" | "abs", amount)
DEFAULT_FAIL_ON: dict[str, Tolerance] = {"anon_mb.total.mean": ("pct", 15.0)}


def parse_fail_on(specs: Sequence[str]) -> dict[str, Tolerance]:
    """`METRIC=5%` (relative) or `METRIC=+2.5` (absolute, in the metric's own unit)."""
    out: dict[str, Tolerance] = {}
    for spec in specs:
        name, sep, tol = spec.partition("=")
        if not sep or not name or not tol:
            raise ValueError(f"expected METRIC=TOL (e.g. pss_mb.total.mean=5%), got {spec!r}")
        out[name] = ("pct", float(tol[:-1])) if tol.endswith("%") else ("abs", float(tol))
    return out


@dataclass(frozen=True, slots=True)
class Delta:
    name: str
    a: float | None
    b: float | None
    delta: float | None
    pct: float | None
    regressed: bool


def compare(
    a: Mapping[str, float], b: Mapping[str, float], fail_on: Mapping[str, Tolerance]
) -> list[Delta]:
    """Every metric of either side. All metrics are costs (lower is better); only the metrics in
    `fail_on` can regress, and only by going up more than their tolerance."""
    for name in fail_on:
        if name not in a or name not in b:
            raise KeyError(f"metric {name!r} is not in both artifacts")
    rows: list[Delta] = []
    for name in sorted(set(a) | set(b)):
        x, y = a.get(name), b.get(name)
        if x is None or y is None:
            rows.append(Delta(name, x, y, None, None, False))
            continue
        d = y - x
        pct = 100 * d / abs(x) if x else (0.0 if d == 0 else float("inf"))
        regressed = False
        if name in fail_on:
            kind, tol = fail_on[name]
            regressed = d > tol if kind == "abs" else (y > 0 if x == 0 else pct > tol)
        rows.append(Delta(name, x, y, d, pct, regressed))
    return rows


def format_rows(rows: Sequence[Delta], only: str = "") -> str:
    lines = [f"{'metric':54} {'A':>12} {'B':>12} {'delta':>11} {'%':>8}"]
    for r in rows:
        if only and only not in r.name:
            continue
        a = "-" if r.a is None else f"{r.a:.2f}"
        b = "-" if r.b is None else f"{r.b:.2f}"
        d = "-" if r.delta is None else f"{r.delta:+.2f}"
        p = "-" if r.pct is None else f"{r.pct:+.1f}"
        lines.append(
            f"{r.name:54} {a:>12} {b:>12} {d:>11} {p:>8}{'  REGRESSED' if r.regressed else ''}"
        )
    return "\n".join(lines)


# ---- spread -----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Spread:
    mean: float
    low: float
    high: float
    rel_range_pct: float  # (max - min) / mean, in percent


def spread(runs: Sequence[Mapping[str, float]]) -> dict[str, Spread]:
    """Run-to-run spread of every metric present in all `runs`."""
    names = set(runs[0]).intersection(*runs[1:]) if runs else set()
    out: dict[str, Spread] = {}
    for n in sorted(names):
        xs = [r[n] for r in runs]
        m = statistics.fmean(xs)
        out[n] = Spread(m, min(xs), max(xs), 100 * (max(xs) - min(xs)) / m if m else 0.0)
    return out


@dataclass(frozen=True, slots=True)
class SetComparison:
    rows: list[Delta]
    spread_a: dict[str, Spread]
    spread_b: dict[str, Spread]
    warnings: list[str]


def _placing(path: Path) -> dict[str, str | None]:
    """What the window was drawn at; None where the artifact does not say."""
    doc = json.loads(path.read_text())
    size = (doc.get("config") or {}).get("window_size")
    monitor = (doc.get("monitor") or {}).get("name")
    return {"window_size": None if size is None else str(size), "monitor": monitor}


def compare_sets(
    a: Sequence[Path],
    b: Sequence[Path],
    fail_on: Mapping[str, Tolerance],
    min_repeats: int = 3,
    allow_different_scenarios: bool = False,
) -> SetComparison:
    """Compare the means of two sets of repeats; every artifact must be valid."""
    for label, paths in (("A", a), ("B", b)):
        if len(paths) < min_repeats:
            raise ArtifactError(
                f"side {label} has {len(paths)} artifact(s); need {min_repeats} repeats"
            )
    runs_a = load_set(a)
    runs_b = load_set(b)
    warnings: list[str] = []
    scen_a, scen_b = _scenario(a[0]), _scenario(b[0])
    if scen_a != scen_b:
        msg = f"sides are different scenarios ({scen_a!r} vs {scen_b!r}); differences are not regressions"
        if not allow_different_scenarios:
            raise ArtifactError(msg + "; pass --allow-different-scenarios to compare anyway")
        warnings.append(msg)
    reg = {tuple(sorted({_regime(p) for p in paths})) for paths in (a, b)}
    if len(reg) > 1:
        warnings.append(
            f"the sides were taken in different memory regimes ({sorted(reg)}): resident and anon "
            "numbers are not comparable"
        )
    placings = [_placing(p) for p in [*a, *b]]
    for key in ("window_size", "monitor"):
        values = sorted({v for p in placings if (v := p[key]) is not None})
        if len(values) > 1:
            warnings.append(f"the runs differ in {key}: {values}")
    sp_a, sp_b = spread(runs_a), spread(runs_b)
    mean_a = {k: v.mean for k, v in sp_a.items()}
    mean_b = {k: v.mean for k, v in sp_b.items()}
    rows = compare(mean_a, mean_b, fail_on)
    for name, (kind, tol) in fail_on.items():
        for label, sp in (("A", sp_a), ("B", sp_b)):
            if kind == "pct" and sp[name].rel_range_pct > tol:
                warnings.append(
                    f"{name}: spread of side {label} is {sp[name].rel_range_pct:.1f} % (> {tol:g} % "
                    "tolerance); the comparison is not conclusive"
                )
    warnings += [w for w in (load_warning(p) for p in [*a, *b]) if w]
    return SetComparison(rows, sp_a, sp_b, warnings)


DEFAULT_SHOWN = (
    "anon_mb",
    "file_mb",
    "shmem_mb",
    "cpu_pct",
    "run_peak",
    "threads_total",
    "swap_mb",
)


def format_set(res: SetComparison, only: str = "") -> str:
    """The comparison of two sets: each side's mean and run-to-run spread, then the delta."""
    lines = [
        f"{'metric':44} {'A mean':>9} {'A spr%':>7} {'B mean':>9} {'B spr%':>7} {'delta':>9} {'%':>7}"
    ]
    for r in res.rows:
        quiet = r.name.endswith((".min", ".max", ".median")) or r.name == "run_peak_t"
        shown = only in r.name if only else r.name.startswith(DEFAULT_SHOWN) and not quiet
        if not shown or r.a is None or r.b is None:
            continue
        sa, sb = res.spread_a[r.name].rel_range_pct, res.spread_b[r.name].rel_range_pct
        flag = "  REGRESSED" if r.regressed else ""
        lines.append(
            f"{r.name:44} {r.a:9.2f} {sa:7.1f} {r.b:9.2f} {sb:7.1f} {r.delta or 0:+9.2f} {r.pct or 0:+7.1f}{flag}"
        )
    return "\n".join(lines)
