"""tools.footprint_scenarios: the scenario table, plans, scratch media and the action schedule."""

import os
from pathlib import Path

import pytest

from tools import footprint_scenarios as sc


def test_every_scenario_has_a_unique_name_and_a_window_to_settle_in():
    table = sc.scenarios()
    assert len(table) == len(set(table))
    for s in table.values():
        assert 0 < s.settle < s.seconds


def test_only_scenarios_whose_meaning_needs_rendering_demand_a_visible_window():
    needs = {n for n, s in sc.scenarios().items() if s.needs_visible}
    assert needs == {"switch", "viz-all"}
    assert not any(s.needs_visible for n, s in sc.scenarios().items() if n.startswith("hidden"))


def test_schedule_releases_actions_when_their_own_time_comes_not_in_a_batch():
    plan = [(10.0, "open", None), (10.3, "select", "Bars"), (10.8, "close", None)]
    s = sc.Schedule(plan, origin=100.0)
    assert s.next_time() == pytest.approx(110.0)
    assert s.due(now=110.1) == [(10.0, "open", None)]  # not select, which is 0.3 s later
    assert s.next_time() == pytest.approx(110.3)
    assert [a[1] for a in s.due(now=120.0)] == ["select", "close"]
    assert s.next_time() is None


def test_schedule_orders_unsorted_plans():
    s = sc.Schedule([(5.0, "b", None), (1.0, "a", None)], origin=0.0)
    assert [a[1] for a in s.due(now=9.0)] == ["a", "b"]


def make_music(root: Path, names: list[str]) -> None:
    for n in names:
        p = root / n
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")


def test_scratch_queue_names_links_by_target_so_a_changed_library_keeps_stable_names(
    tmp_path: Path,
):
    music, dest = tmp_path / "m", tmp_path / "q"
    make_music(music, ["a/one.mp3", "b/two.wma"])
    sc.scratch_queue(music, dest)
    first = {p.name: os.readlink(p) for p in dest.iterdir()}
    make_music(music, ["0/new.mp3"])  # sorts before the others: index-based names would shift
    sc.scratch_queue(music, dest)
    second = {p.name: os.readlink(p) for p in dest.iterdir()}
    assert set(first.items()) <= set(second.items())
    assert len(second) == 3


def test_scratch_queue_drops_links_to_files_that_are_gone_and_survives_broken_links(tmp_path: Path):
    music, dest = tmp_path / "m", tmp_path / "q"
    make_music(music, ["a/one.mp3", "a/two.mp3"])
    sc.scratch_queue(music, dest)
    (music / "a" / "two.mp3").unlink()
    sc.scratch_queue(music, dest)  # the old link to two.mp3 is broken now
    assert [os.readlink(p) for p in dest.iterdir()] == [str(music / "a" / "one.mp3")]


def test_scratch_queue_skips_non_audio_files(tmp_path: Path):
    music, dest = tmp_path / "m", tmp_path / "q"
    make_music(music, ["cover.jpg", "t.mp3"])
    sc.scratch_queue(music, dest)
    assert len(list(dest.iterdir())) == 1


def test_the_reclaim_scenario_runs_in_its_own_cgroup_and_reclaims_once_between_segments():
    r = sc.scenarios()["hidden-reclaim"]
    assert r.cgroup and not r.needs_visible
    plan = r.plan() if r.plan else []
    assert [a[1] for a in plan].count("reclaim") == 1
    t_reclaim = next(a[0] for a in plan if a[1] == "reclaim")
    names = [(a[0], a[2]) for a in plan if a[1] == "segment"]
    assert any(a[1] == "zeroscan" and a[0] < t_reclaim for a in plan)
    assert (20.0, "before") in names and any(t > t_reclaim for t, _ in names)
    assert r.seconds > max(t for t, _ in names)


def test_schedule_remaining_lists_what_has_not_run_yet():
    s = sc.Schedule([(1.0, "a", None), (50.0, "b", "x"), (60.0, "c", None)], origin=0.0)
    assert s.remaining() == [(1.0, "a", None), (50.0, "b", "x"), (60.0, "c", None)]
    s.due(now=10.0)
    assert s.remaining() == [(50.0, "b", "x"), (60.0, "c", None)]
    s.due(now=100.0)
    assert s.remaining() == []


def test_a_run_must_last_longer_than_its_plan_and_a_plan_less_scenario_has_no_minimum():
    assert sc.min_seconds([(5.0, "a", None), (140.0, "segment", "end")]) == pytest.approx(140.0)
    assert sc.min_seconds([]) == 0.0
    r = sc.scenarios()["hidden-reclaim"]
    assert r.seconds >= sc.min_seconds(r.plan() if r.plan else [])


def test_actions_can_be_filtered_out_by_kind_for_a_variant_run():
    plan = [(5.0, "zeroscan", None), (6.0, "reclaim", "1G"), (7.0, "segment", "x")]
    assert [a[1] for a in sc.without_kinds(plan, {"zeroscan"})] == ["reclaim", "segment"]
    assert sc.without_kinds(plan, set()) == plan
