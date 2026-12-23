"""tools.footprint_loop.drive: the sampling loop with a fake sampler and a fake clock."""

from typing import Any

import pytest

from tools import footprint_loop as fl


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += max(s, 0.0)


class Sampler:
    def __init__(self) -> None:
        self.ticks: list[float] = []

    def tick(self, now: float) -> None:
        self.ticks.append(now)


def drive(plan, total, *, clock=None, loaded_after=1, do_action=None, **kw):
    clock = clock or Clock()
    calls = {"marks": 0}
    ran: list[tuple[str, Any]] = []

    def marks() -> dict[str, float]:
        calls["marks"] += 1
        return {"loaded": 1.0} if calls["marks"] > loaded_after else {}

    def act(kind: str, arg: Any) -> dict[str, Any]:
        ran.append((kind, arg))
        return do_action(kind, arg) if do_action else {}

    sampler = Sampler()
    res = fl.drive(
        sampler=sampler, marks=marks, do_action=act, plan=plan, total=total, interval=1.0,
        clock=clock, sleep=clock.sleep, **kw,
    )  # fmt: skip
    return res, sampler, ran, clock


def test_every_planned_action_runs_at_its_own_time_and_the_result_counts_them():
    plan = [
        (2.0, "open", None),
        (2.3, "select", "Bars"),
        (2.8, "close", None),
        (6.0, "segment", "end"),
    ]
    res, sampler, ran, _clock = drive(plan, total=8.0)
    assert [r[0] for r in ran] == ["open", "select", "close", "segment"]
    assert (res.plan_run, res.plan_total) == (4, 4)
    times = {e["label"]: e["t"] - res.t_loaded for e in res.events if e["label"] != "loaded"}
    assert times["select"] - times["open"] == pytest.approx(0.3, abs=0.05)  # not batched
    assert times["close"] - times["select"] == pytest.approx(0.5, abs=0.05)
    assert sampler.ticks and sampler.ticks[0] == pytest.approx(0.0)


def test_a_plan_that_does_not_fit_in_the_run_fails_it_naming_what_never_ran():
    plan = [(5.0, "reclaim", "1G"), (140.0, "segment", "end")]
    with pytest.raises(fl.PlanIncomplete, match=r"never ran.*segment"):
        drive(plan, total=100.0)


def test_a_plan_whose_actions_all_fall_after_the_end_is_a_failure_not_an_empty_success():
    with pytest.raises(fl.PlanIncomplete, match="never ran"):
        drive([(500.0, "key", "n")], total=10.0)


def test_a_scenario_without_a_plan_runs_for_its_duration_and_is_fine():
    res, sampler, ran, _ = drive([], total=5.0)
    assert (res.plan_run, res.plan_total) == (0, 0)
    assert ran == [] and len(sampler.ticks) >= 5


def test_the_window_never_loading_times_out():
    with pytest.raises(TimeoutError, match="did not finish loading"):
        drive([], total=5.0, loaded_after=10**9, load_timeout=20.0)


def test_extra_fields_returned_by_an_action_are_recorded_on_its_event():
    res, *_ = drive(
        [(1.0, "reclaim", "1G"), (2.0, "segment", "end")],
        total=4.0,
        do_action=lambda k, a: {"fully_reclaimed": False} if k == "reclaim" else {},
    )
    ev = next(e for e in res.events if e["label"] == "reclaim")
    assert ev["fully_reclaimed"] is False and ev["arg"] == "1G" and ev["planned"] == 1.0


def test_a_failing_action_fails_the_run():
    def boom(kind: str, arg: Any) -> dict[str, Any]:
        raise RuntimeError("no library card named 'X'")

    with pytest.raises(RuntimeError, match="no library card"):
        drive([(1.0, "select", "X")], total=4.0, do_action=boom)


def test_on_tick_and_on_loaded_hooks_are_called():
    ticks, loaded = [], []
    drive([], total=3.0, on_tick=ticks.append, on_loaded=loaded.append)
    assert loaded and len(ticks) >= 3


def test_cli_refuses_a_duration_shorter_than_the_plan_before_starting_anything(capsys):
    from tools import footprint as f

    with pytest.raises(SystemExit) as e:
        f.main(["run", "hidden-reclaim", "--seconds", "100"])
    assert "plan needs" in str(e.value)


def test_every_run_option_given_on_the_command_line_reaches_the_run_options():
    import argparse

    from tools import footprint as f

    ns = argparse.Namespace(
        seconds=50.0, env=["A=1"], app_arg=["--x"], launcher_arg=["--y"], probe=True,
        tracemalloc=True, blank_page="about:blank", allow_visible=False, skip_action=["zeroscan"],
    )  # fmt: skip
    o = f.options_from_args(ns, "lab")
    assert (o.label, o.seconds, o.env, o.app_args, o.launcher_args) == (
        "lab",
        50.0,
        {"A": "1"},
        ["--x"],
        ["--y"],
    )
    assert o.probe is True and o.tracemalloc and o.blank_page == "about:blank"
    assert o.visible is False and o.skip_actions == {"zeroscan"}
