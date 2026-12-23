"""The sampling loop of a run, with its clock, sampler and actions injected (so it is testable).

`drive` ticks the sampler every `interval` seconds, waits for the window to load, then runs each
planned action at its own time and ends `total` seconds after the load. A run whose plan did not
fully execute is a failed run (`PlanIncomplete`): the loop never ends quietly with actions left.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from tools.footprint_scenarios import Action, Schedule


class PlanIncomplete(RuntimeError):
    pass


@dataclass
class DriveResult:
    t_loaded: float
    events: list[dict[str, Any]]
    end: float  # seconds since the start of the loop
    plan_run: int
    plan_total: int


def drive(
    *,
    sampler: Any,
    marks: Callable[[], dict[str, Any]],
    do_action: Callable[[str, Any], dict[str, Any] | None],
    plan: Sequence[Action],
    total: float,
    interval: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    on_tick: Callable[[float], None] | None = None,
    on_loaded: Callable[[float], None] | None = None,
    load_timeout: float = 120.0,
) -> DriveResult:
    t0 = clock()

    def now() -> float:
        return clock() - t0

    events: list[dict[str, Any]] = []
    schedule: Schedule | None = None
    t_loaded: float | None = None
    next_sample = 0.0
    ran = 0
    while True:
        n = now()
        if schedule is not None:
            for rel, kind, arg in schedule.due(n):
                extra = do_action(kind, arg) or {}
                events.append({"t": now(), "planned": rel, "label": kind, "arg": arg, **extra})
                ran += 1
        if n >= next_sample:
            next_sample = n + interval
            sampler.tick(n)
            if t_loaded is None:
                if "loaded" in marks():
                    t_loaded = now()
                    events.append({"t": t_loaded, "label": "loaded"})
                    schedule = Schedule(plan, origin=t_loaded)
                    if on_loaded is not None:
                        on_loaded(t_loaded)
            elif n - t_loaded >= total:
                break
            if on_tick is not None:
                on_tick(n)
        if t_loaded is None and n > load_timeout:
            raise TimeoutError(f"window did not finish loading in {load_timeout:.0f} s")
        wake = [next_sample]
        if schedule is not None and (nxt := schedule.next_time()) is not None:
            wake.append(nxt)
        sleep(max(0.001, min(wake) - now()))  # always progress (float rounding at the edge)
    left = schedule.remaining() if schedule is not None else list(plan)
    if left:
        raise PlanIncomplete(
            "plan actions never ran: "
            + ", ".join(f"{k}@{t:g}s" for t, k, _ in left)
            + f" (the run lasted {total:g} s after the load)"
        )
    return DriveResult(t_loaded or 0.0, events, now(), ran, len(plan))
