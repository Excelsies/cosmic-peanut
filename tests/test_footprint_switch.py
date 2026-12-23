"""tools.footprint_switch: per-transition timeline from a probe dump (synthetic dump)."""

import pytest

from tools import footprint_switch as fs

REQ = 10_000.0
P = 100 / 3  # the run's steady draw interval: 30 frames a second
READY = REQ + 500


def every(step: float, start: float, end: float) -> list[float]:
    return [start + step * k for k in range(int((end - start) / step + 1e-6) + 1)]


def dump():
    # the old plugin misses five frames while the new one loads (a 200 ms gap)
    old_draws = [REQ + P * k for k in range(-90, 58) if not 3 < k < 9]
    # half rate for the first 500 ms after ready, then the steady rate
    new_draws = every(2 * P, READY, READY + 467) + every(P, REQ + 1000, REQ + 9000)
    new_draws += every(P, REQ + 9400, REQ + 12_000)  # the NEXT switch stalls it from 9000
    shell = every(P / 2, REQ - 3000, REQ + 12_000)
    shell = [t for t in shell if not REQ + 2051 < t < REQ + 2149]  # the old iframe's removal
    return {
        "now": REQ + 30_000,
        "raf": shell,
        "ev": [
            [REQ, "switch_request", "Bars->Undertow"],
            [REQ + 5, "iframe_src", "/v/x/undertow/"],
            [REQ + 6, "iframe_added", "Visualizer: Undertow"],
            [REQ + 2100, "iframe_removed", "Visualizer: Bars"],  # old one
            [REQ + 9000, "switch_request", "Undertow->Orbit"],
        ],
        "frames": {
            "old": {
                "path": "/v/x/bars/",
                "ev": [[1_000, "doc_start", None], [1_500, "port_ready", None]],
                "draws": old_draws,
            },
            "new": {
                "path": "/v/x/undertow/",
                "ev": [
                    [REQ + 20, "doc_start", None],
                    [REQ + 150, "load", None],
                    [REQ + 300, "getContext", {"type": "webgl2", "ms": 4}],
                    [REQ + 310, "getContext", {"type": "2d", "ms": 1.5}],
                    [READY, "first_draw", "drawArrays"],
                    [READY, "port_ready", None],
                    [REQ + 1_200, "click_received", None],
                    [REQ + 700, "perf", {"fps": 30, "renderScale": 1}],
                    [REQ + 800, "canvas_size", {"w": 1920, "h": 1080}],
                ],
                "draws": new_draws,
            },
        },
    }


def test_times_are_milliseconds_after_the_request():
    t = fs.analyze(dump())[0]
    assert t["label"] == "Bars->Undertow"
    assert t["iframe_added_ms"] == pytest.approx(6)
    assert t["doc_start_ms"] == pytest.approx(20)
    assert t["load_ms"] == pytest.approx(150)
    assert t["getContext_ms"] == pytest.approx(300)
    assert t["getContext_cost_ms"] == pytest.approx(5.5)
    assert t["first_draw_ms"] == pytest.approx(500)
    assert t["ready_ms"] == pytest.approx(500)
    assert t["click_ms"] == pytest.approx(1200)
    assert t["old_removed_ms"] == pytest.approx(2100)


def test_each_stream_has_its_own_cadence():
    c = fs.analyze(dump())[0]["cadence_ms"]
    assert c == {k: pytest.approx(v) for k, v in {"shell": P / 2, "old": P, "new": P}.items()}


def test_cadence_is_the_runs_own_steady_draw_interval():
    d = dump()
    old = d["frames"]["old"]["draws"]
    # long before the steady window it drew twice as fast: more stamps, not this run's cadence
    old[:0] = every(P / 2, REQ - 20_000, REQ - 3100)
    assert fs.analyze(d)[0]["cadence_ms"]["old"] == pytest.approx(P)


def test_load_crossfade_and_teardown_give_worst_gap_and_missed_frames_per_stream():
    w = fs.analyze(dump())[0]["windows"]
    assert set(w) == {"load", "crossfade", "teardown"}
    assert w["load"]["old"] == {"max_gap_ms": pytest.approx(200), "missed": 5}
    assert w["load"]["new"] is None  # it has not drawn yet
    assert w["load"]["shell"]["missed"] == 0
    assert w["crossfade"]["new"] == {"max_gap_ms": pytest.approx(2 * P), "missed": 7}
    assert w["teardown"]["shell"] == {"max_gap_ms": pytest.approx(100), "missed": 5}
    assert w["teardown"]["new"] == {"max_gap_ms": pytest.approx(P), "missed": 0}


def test_a_stall_across_a_window_boundary_is_split_between_the_windows():
    ts = [0.0, 100.0, 1100.0, 1200.0]  # nothing from 100 to 1100 at a 100 ms cadence
    assert fs.gap_stats(ts, 0, 600, 100) == {"max_gap_ms": 500, "missed": 4}
    assert fs.gap_stats(ts, 600, 1200, 100) == {"max_gap_ms": 500, "missed": 5}


def test_a_stream_that_should_still_be_drawing_counts_the_open_interval():
    assert fs.gap_stats([0.0, 100.0], 0, 600, 100) == {"max_gap_ms": 100, "missed": 0}
    open_ = fs.gap_stats([0.0, 100.0], 0, 600, 100, drawing_until=600)
    assert open_ == {"max_gap_ms": 500, "missed": 4}
    assert fs.gap_stats([], 0, 600, 100, drawing_until=600) is None  # it never started


def test_a_new_plugin_that_freezes_after_ready_is_not_reported_as_clean():
    d = dump()
    d["frames"]["new"]["draws"] = every(P, READY + 10, READY + 1000)  # last at REQ + 1476.7
    w = fs.analyze(d)[0]["windows"]
    assert w["crossfade"]["new"]["max_gap_ms"] == pytest.approx(523.3, abs=0.1)
    assert w["teardown"]["new"] == {"max_gap_ms": pytest.approx(600), "missed": 18}


def test_too_few_draws_to_know_a_cadence_leaves_missed_unknown_with_the_reason():
    d = dump()
    # a slow start and then nothing: the median of these would call the stall clean
    d["frames"]["new"]["draws"] = [READY + 10, READY + 410, READY + 810, READY + 1210]
    row = fs.analyze(d)[0]
    assert row["cadence_ms"]["new"] is None
    for window in ("crossfade", "teardown"):
        new = row["windows"][window]["new"]
        assert new["missed"] is None and new["max_gap_ms"] > 0
        assert new["missed_unknown"] == "3 intervals after ready, 10 needed for a cadence"
    assert "missed_unknown" not in row["windows"]["crossfade"]["old"]


def test_ten_intervals_after_ready_are_enough_for_a_cadence():
    d = dump()
    d["frames"]["new"]["draws"] = every(P, READY + 10, READY + 10 + 10 * P)
    row = fs.analyze(d)[0]
    assert row["cadence_ms"]["new"] == pytest.approx(P)
    assert row["windows"]["teardown"]["new"]["missed"] > 0
    assert "missed_unknown" not in row["windows"]["teardown"]["new"]


def test_an_old_plugin_that_stops_early_counts_until_the_crossfade_ends_and_not_after():
    d = dump()
    d["frames"]["old"]["draws"] = every(P, REQ - 3000, REQ)  # nothing after the request
    w = fs.analyze(d)[0]["windows"]
    assert w["load"]["old"]["max_gap_ms"] == pytest.approx(500)
    assert w["crossfade"]["old"]["max_gap_ms"] == pytest.approx(1500)
    assert w["teardown"]["old"] is None  # disposed: it is not expected to draw


def test_plugins_that_skip_unchanged_frames_are_named_on_the_row():
    d = dump()
    assert fs.analyze(d)[0]["may_skip_frames"] == ["Bars"]
    d["ev"][0][2] = "Orbit->Marbling"
    d["ev"][-1][2] = "Orbit->Pulsar"
    rows = fs.analyze(d)
    assert [r["may_skip_frames"] for r in rows] == [["Marbling"], []]


def test_a_permanently_slow_plugin_shows_against_the_runs_settled_rate():
    reqs = [REQ, REQ + 5000, REQ + 10_000]
    frames = {}
    for i, (t, step) in enumerate(zip(reqs, (P / 2, P, P / 2), strict=True)):
        frames[str(i)] = {
            "path": "/p",
            "ev": [[t + 20, "doc_start", None], [t + 500, "port_ready", None]],
            "draws": every(step, t + 500, t + 4999),
        }
    d = {
        "now": REQ + 15_500,
        "raf": [],
        "ev": [[t, "switch_request", "A->B"] for t in reqs],
        "frames": frames,
    }
    rows = fs.analyze(d)
    assert rows[1]["cadence_ms"]["new"] == pytest.approx(P)
    assert rows[1]["settled_fps"] == pytest.approx(30, abs=1)
    assert rows[1]["run_settled_fps"] == pytest.approx(60, abs=1)
    assert rows[1]["settled_vs_run"] == pytest.approx(0.5, abs=0.02)
    assert rows[0]["settled_vs_run"] == pytest.approx(1.0, abs=0.02)


def test_no_window_reaches_into_the_next_switch():
    d = dump()
    d["ev"][3][0] = REQ + 8900  # removal so late that removed + 500 is past the next request
    w = fs.analyze(d)[0]["windows"]["teardown"]["new"]
    assert w == {"max_gap_ms": pytest.approx(P), "missed": 0}  # not the next switch's 400 ms


def test_new_plugin_fps_in_250_ms_buckets_from_ready_and_time_to_90_percent():
    t = fs.analyze(dump())[0]
    assert t["fps_250ms"][:3] == [16, 16, 32]
    assert len(t["fps_250ms"]) == 34  # ready to the next request, whole buckets only
    assert t["settled_fps"] == pytest.approx(30, abs=1)
    assert t["to_90pct_ms"] == pytest.approx(500)


def test_a_plugin_that_stops_drawing_shows_zero_buckets_up_to_the_end_of_the_dump():
    d = dump()
    d["ev"] = d["ev"][:-1]  # the last transition
    d["now"] = READY + 3000 + 500  # the last flush may be 500 ms old
    d["frames"]["new"]["draws"] = every(P, READY, READY + 990)
    t = fs.analyze(d)[0]
    assert len(t["fps_250ms"]) == 12
    assert t["fps_250ms"][4:] == [0] * 8
    assert t["settled_fps"] == 0 and t["to_90pct_ms"] is None


def test_less_than_two_seconds_after_ready_has_no_settled_rate():
    d = dump()
    d["ev"][-1][0] = READY + 1900
    t = fs.analyze(d)[0]
    assert t["settled_fps"] is None and t["to_90pct_ms"] is None


def test_perf_messages_and_canvas_sizes_of_the_new_frame_are_listed():
    t = fs.analyze(dump())[0]
    assert t["perf"] == [{"ms": pytest.approx(700), "fps": 30, "renderScale": 1}]
    assert t["canvas_sizes"] == [{"ms": pytest.approx(800), "w": 1920, "h": 1080}]


def test_missing_events_are_none_and_nothing_is_windowed_without_ready():
    d = dump()
    d["ev"] = d["ev"][:-1]
    d["frames"]["new"]["ev"] = [[REQ + 20, "doc_start", None]]
    t = fs.analyze(d)[0]
    assert t["ready_ms"] is None and t["getContext_ms"] is None
    assert t["getContext_cost_ms"] is None and t["click_ms"] is None
    assert t["windows"] == {"load": None, "crossfade": None, "teardown": None}
    assert t["fps_250ms"] == [] and t["to_90pct_ms"] is None


def test_a_dump_without_draw_stamps_has_stage_times_only():
    d = dump()
    for f in d["frames"].values():
        del f["draws"]
    t = fs.analyze(d)[0]
    assert t["ready_ms"] == pytest.approx(500)
    assert t["cadence_ms"] == {"shell": pytest.approx(P / 2), "old": None, "new": None}
    assert t["windows"] == {"load": None, "crossfade": None, "teardown": None}
    assert t["fps_250ms"] == []


def test_timed_wrapper_records_start_and_duration_of_every_call_even_when_it_raises():
    from tools import footprint_app as fa

    store: list = []
    f = fa.timed_wrapper(lambda x: x * 2, store)
    assert f(21) == 42

    def boom() -> None:
        raise ValueError

    g = fa.timed_wrapper(boom, store)
    with pytest.raises(ValueError):
        g()
    assert len(store) == 2 and all(r[1] >= 0 for r in store)


def test_host_counts_group_requests_by_status_and_sum_settings_saves_in_the_window():
    host = {
        "requests": [
            [10.0, "/a", 200, 5],
            [10.5, "/b", 304, 0],
            [10.6, "/c", 304, 0],
            [99.0, "/d", 200, 1],
        ],
        "settings_saves": [[10.2, 0.004], [10.3, 0.006], [50.0, 1.0]],
        "clicks": [[10.7, 0.001]],
    }
    c = fs.host_counts(host, start_ms=10_000.0, end_ms=11_000.0)
    assert c["requests_by_status"] == {"200": 1, "304": 2}
    assert c["settings_saves"] == {
        "n": 2,
        "total_ms": pytest.approx(10.0),
        "max_ms": pytest.approx(6.0),
    }
    assert c["click_ms_after_start"] == [pytest.approx(700.0)]


def test_a_request_that_switched_nothing_is_not_credited_with_a_later_transitions_frames():
    d = dump()
    # the second request's frame exists; remove the first request's own frame
    d["frames"]["new"]["ev"] = [
        [REQ + 9_030, "doc_start", None],
        [REQ + 9_500, "port_ready", None],
    ]
    first, second = fs.analyze(d)[0], fs.analyze(d)[1]
    assert first["ready_ms"] is None and first["load_ms"] is None
    assert second["ready_ms"] == pytest.approx(500)


def test_bounded_log_keeps_the_newest_rows_and_counts_what_it_dropped():
    from tools import footprint_app as fa

    log = fa.BoundedLog(3)
    for i in range(5):
        log.append([i])
    assert list(log) == [[2], [3], [4]]
    assert log.dropped == 2
    assert fa.BoundedLog(3).dropped == 0


def test_assert_bound_fails_loudly_when_a_target_is_not_our_wrapper():
    from tools import footprint_app as fa

    class Target:
        def go(self) -> int:
            return 1

    with pytest.raises(RuntimeError, match=r"Target\.go"):
        fa.assert_bound([(Target, "go")])
    Target.go = fa.timed_wrapper(Target.go, fa.BoundedLog(2))  # type: ignore[method-assign]
    fa.assert_bound([(Target, "go")])  # no error


def test_unfired_names_the_wrappers_that_a_scenario_should_have_triggered():
    stats = {"requests": [[1.0, "/", 200, 1]], "settings_saves": [], "clicks": []}
    assert fs.unfired(stats, ran_select=False) == []
    assert fs.unfired(stats, ran_select=True) == ["settings_saves"]
    assert fs.unfired({**stats, "requests": []}, ran_select=False) == ["requests"]
