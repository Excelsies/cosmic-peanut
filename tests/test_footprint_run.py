"""tools.footprint_report: the artifact summaries computed from raw snapshots."""

import pytest

from tools import footprint_proc as fp
from tools import footprint_summaries as fsum

MB = 1024 * 1024


def test_thread_cpu_pct_is_percent_of_one_core_between_first_and_last_snapshot_after_settle():
    snaps = [
        {"t": 0.0, "ticks": {1: ("python", 0), 2: ("worker", 0)}},
        {"t": 10.0, "ticks": {1: ("python", 100), 2: ("worker", 10)}},
        {"t": 20.0, "ticks": {1: ("python", 300), 2: ("worker", 10)}},
    ]
    pct, partial = fsum.thread_cpu_pct(snaps, settle=10.0, hz=100)
    assert pct["python"] == pytest.approx(20.0)  # 200 ticks / 100 Hz = 2 CPU-s over 10 s
    assert pct["worker"] == pytest.approx(0.0)
    assert next(iter(pct)) == "python"  # busiest first
    assert partial == []


def test_a_thread_started_late_counts_from_its_first_sighting_and_is_reported_partial():
    snaps = [
        {"t": 0.0, "ticks": {1: ("python", 0)}},
        {"t": 10.0, "ticks": {1: ("python", 0), 3: ("late", 50)}},
        {"t": 20.0, "ticks": {1: ("python", 0), 3: ("late", 150)}},
    ]
    pct, partial = fsum.thread_cpu_pct(snaps, settle=0.0, hz=100)
    assert pct["late"] == pytest.approx(5.0)  # 100 ticks = 1 CPU-s over the 20 s window
    assert partial == ["late"]


def test_a_thread_that_exited_counts_what_it_used_until_last_seen_and_is_partial():
    snaps = [
        {"t": 0.0, "ticks": {1: ("python", 0), 2: ("gone", 0)}},
        {"t": 10.0, "ticks": {1: ("python", 0), 2: ("gone", 100)}},
        {"t": 20.0, "ticks": {1: ("python", 0)}},
    ]
    pct, partial = fsum.thread_cpu_pct(snaps, settle=0.0, hz=100)
    assert pct["gone"] == pytest.approx(5.0)
    assert partial == ["gone"]


def test_thread_cpu_pct_needs_two_snapshots():
    assert fsum.thread_cpu_pct([{"t": 5.0, "ticks": {1: ("a", 1)}}], 0.0, 100) == ({}, [])


def test_class_summary_sums_processes_of_a_role_per_snapshot_then_averages_snapshots():
    classes = [
        {"t": 1.0, "pid": 1, "role": "web", "classes": {"anon_heap": 10 * MB}},
        {"t": 1.0, "pid": 2, "role": "web", "classes": {"anon_heap": 5 * MB}},
        {"t": 2.0, "pid": 1, "role": "web", "classes": {"anon_heap": 20 * MB}},
        {"t": 0.0, "pid": 1, "role": "web", "classes": {"anon_heap": 999 * MB}},  # before settle
    ]
    out = fsum.class_summary(classes, settle=1.0)
    assert out == {"web": {"anon_heap": pytest.approx((15 + 20) / 2)}}


def test_class_summary_counts_a_pid_once_when_two_snapshots_share_a_timestamp():
    classes = [
        {"t": 5.0, "pid": 1, "role": "web", "classes": {"anon_heap": 10 * MB}},
        {"t": 5.0, "pid": 1, "role": "web", "classes": {"anon_heap": 10 * MB}},  # final = tick
    ]
    assert fsum.class_summary(classes, settle=0.0) == {"web": {"anon_heap": pytest.approx(10.0)}}


def test_gpu_summary_counts_only_pids_of_the_tree_after_settle():
    gpu = [
        {"t": 1.0, "mb": {"10": 100, "99": 9000}},
        {"t": 6.0, "mb": {"10": 30, "11": 12, "99": 9000}},
        {"t": 11.0, "mb": {"10": 50, "11": 12}},
    ]
    out = fsum.gpu_summary(gpu, tree=[10, 11], settle=5.0)
    assert out == {"mean": pytest.approx((42 + 62) / 2), "max": 62.0}


def test_gpu_summary_without_samples_is_none_not_zero():
    assert fsum.gpu_summary([], [1], 0.0) is None
    assert fsum.gpu_summary([{"t": 1.0, "mb": {}}], [1], 5.0) is None


def _sample(t: float, pss: int) -> fp.Sample:
    p = fp.ProcSample("host", "h", 0, 1, pss, pss, pss, 0, 0)
    return fp.Sample(t, {1: p})


def test_segment_summaries_name_the_segments_they_could_not_summarize():
    samples = [_sample(float(t), 10 * MB) for t in range(0, 30)]
    events = [
        {"t": 0.0, "label": "segment", "arg": "A"},
        {"t": 20.0, "label": "segment", "arg": "B"},
        {"t": 21.0, "label": "segment", "arg": "end"},  # B is shorter than the settle time
    ]
    segs, dropped = fsum.segment_summaries(samples, events, settle=5.0, hz=100)
    assert [s["name"] for s in segs] == ["A"]
    assert [d["name"] for d in dropped] == ["B"]
    assert "no samples" in dropped[0]["reason"]
