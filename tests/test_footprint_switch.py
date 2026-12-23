"""tools.footprint_switch: per-transition timeline from a probe dump (synthetic dump)."""

import pytest

from tools import footprint_switch as fs

REQ = 10_000.0


def raf(start: float, end: float, step: float, stall: tuple[float, float] | None = None):
    """Timestamps from start to end every `step` ms, with an optional [from, to] hole."""
    out, t = [], start
    while t <= end:
        if not (stall and stall[0] < t < stall[1]):
            out.append(t)
        t += step
    return out


def dump():
    old_raf = raf(9_000, 10_900, 16.0, stall=(10_200, 10_320))  # a 120 ms hole while loading
    # throttled new iframe: 33 ms until the click at +1500, then 16 ms
    new_raf = raf(REQ + 600, REQ + 1_500, 33.0) + raf(REQ + 1_516, REQ + 9_000, 16.0)
    return {
        "ev": [
            [REQ, "switch_request", "Bars->Undertow"],
            [REQ + 5, "iframe_src", "/v/x/undertow/"],
            [REQ + 6, "iframe_added", "Visualizer: Undertow"],
            [REQ + 900, "iframe_removed", "Visualizer: Bars"],  # old one
            [REQ + 20_000, "switch_request", "Undertow->Orbit"],
        ],
        "frames": {
            "old": {
                "path": "/v/x/bars/",
                "ev": [[8_000, "doc_start", None], [8_500, "port_ready", None]],
                "raf": old_raf,
            },
            "new": {
                "path": "/v/x/undertow/",
                "ev": [
                    [REQ + 20, "doc_start", None],
                    [REQ + 150, "load", None],
                    [REQ + 300, "getContext", {"type": "webgl2", "ms": 4}],
                    [REQ + 500, "port_ready", None],
                    [REQ + 1_500, "click_received", None],
                    [REQ + 700, "perf", {"fps": 30, "renderScale": 1, "throttled": True}],
                    [REQ + 800, "canvas_size", {"w": 1920, "h": 1080}],
                ],
                "raf": new_raf,
            },
        },
    }


def test_times_are_milliseconds_after_the_request():
    t = fs.analyze(dump())[0]
    assert t["label"] == "Bars->Undertow"
    assert t["iframe_added_ms"] == pytest.approx(6)
    assert t["load_ms"] == pytest.approx(150)
    assert t["getContext_ms"] == pytest.approx(300)
    assert t["ready_ms"] == pytest.approx(500)
    assert t["click_ms"] == pytest.approx(1500)
    assert t["old_removed_ms"] == pytest.approx(900)


def test_throttle_lifts_at_the_third_consecutive_interval_under_20_ms():
    t = fs.analyze(dump())[0]
    assert t["throttle_lifted_ms"] == pytest.approx(1_564, abs=20)


def test_a_new_iframe_that_stays_throttled_reports_no_lift():
    d = dump()
    d["frames"]["new"]["raf"] = raf(REQ + 600, REQ + 9_000, 33.0)
    assert fs.analyze(d)[0]["throttle_lifted_ms"] is None


def test_gaps_over_25_ms_are_summed_and_the_largest_reported_per_window():
    t = fs.analyze(dump())[0]
    a = t["windows"]["request_to_ready_old"]
    assert a["max_gap_ms"] == pytest.approx(128, abs=1)  # the hole between 10_200 and 10_328
    assert a["n_over_25"] == 1
    assert a["sum_over_25_ms"] == pytest.approx(a["max_gap_ms"])


def test_the_four_windows_cover_the_four_questions():
    t = fs.analyze(dump())[0]
    assert set(t["windows"]) == {
        "request_to_ready_old",
        "ready_to_plus_1500_old",
        "ready_to_plus_1500_new",
        "removal_pm_300_new",
        "removal_pm_300_top",
        "next_5s_new",
    }


def test_perf_messages_and_canvas_sizes_of_the_new_frame_are_listed():
    t = fs.analyze(dump())[0]
    assert t["perf"] == [{"ms": pytest.approx(700), "fps": 30, "renderScale": 1, "throttled": True}]
    assert t["canvas_sizes"] == [{"ms": pytest.approx(800), "w": 1920, "h": 1080}]


def test_the_last_transition_has_no_successor_and_missing_events_are_none():
    d = dump()
    d["ev"] = d["ev"][:-1]
    d["frames"]["new"]["ev"] = [[REQ + 20, "doc_start", None]]
    t = fs.analyze(d)[0]
    assert t["ready_ms"] is None and t["getContext_ms"] is None


def test_gaps_helper_ignores_samples_outside_the_window():
    g = fs.gaps([0, 16, 32, 200, 216, 500], 0, 220)
    assert g == {"max_gap_ms": 168, "sum_over_25_ms": 168, "n_over_25": 1}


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
        [REQ + 20_030, "doc_start", None],
        [REQ + 20_500, "port_ready", None],
    ]
    d["frames"]["new"]["raf"] = []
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


def test_the_shells_own_raf_series_covers_the_removal_window_the_removed_iframe_cannot():
    d = dump()
    removal = REQ + 900
    d["raf"] = [t for t in raf(REQ, REQ + 2000, 16.0) if not (removal - 40 < t < removal + 120)]
    w = fs.analyze(d)[0]["windows"]["removal_pm_300_top"]
    assert w["max_gap_ms"] > 150
    assert w["n_over_25"] == 1


def test_without_a_top_series_the_top_window_is_none():
    assert fs.analyze(dump())[0]["windows"]["removal_pm_300_top"] is None
