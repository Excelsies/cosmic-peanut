"""tools.footprint_report: summaries of a run, flat metric names, compare and spread."""

import json
from pathlib import Path

import pytest

from tools import footprint_proc as fp
from tools import footprint_report as fr

MB = 1024 * 1024


def ps(role: str, pss_mb: float, ticks: int = 0, threads: int = 4) -> fp.ProcSample:
    pss = int(pss_mb * MB)
    return fp.ProcSample(
        role=role, comm=role, ticks=ticks, threads=threads, rss=pss * 2, pss=pss, uss=pss // 2,
        vol=0, invol=0,
    )  # fmt: skip


def run_samples() -> list[fp.Sample]:
    """30 s at 1 Hz: host 100 MB growing 1 MB/10 s at 10% of a core; web 200 MB flat at 20%."""
    out: list[fp.Sample] = []
    for i in range(31):
        out.append(
            fp.Sample(
                float(i),
                {
                    10: ps("host", 100 + i / 10, ticks=10 * i),  # 10 ticks/s of 100 = 10%
                    20: ps("web", 200, ticks=20 * i),
                    21: ps("web", 50, ticks=0),
                },
            )
        )
    return out


def test_summary_headline_is_total_pss_over_the_window_after_settle():
    s = fr.summarize(run_samples(), settle_s=10.0, hz=100)
    assert s["window"]["seconds"] == pytest.approx(20.0)
    # at t=10..30: host 101.0..103.0 (mean 102.0) + 250
    assert s["pss_mb"]["total"]["mean"] == pytest.approx(352.0)
    assert s["pss_mb"]["total"]["max"] == pytest.approx(353.0)
    assert s["pss_mb"]["total"]["min"] == pytest.approx(351.0)


def test_summary_splits_by_role_and_counts_each_process_of_a_role():
    s = fr.summarize(run_samples(), settle_s=0.0, hz=100)
    assert s["processes"]["host"]["pss_mb"]["mean"] == pytest.approx(101.5)
    assert s["processes"]["web"]["pss_mb"]["mean"] == pytest.approx(200.0)
    assert s["processes"]["web#2"]["pss_mb"]["mean"] == pytest.approx(50.0)
    assert s["pss_mb"]["by_role"]["web"]["mean"] == pytest.approx(250.0)


def test_summary_cpu_is_percent_of_one_core_over_the_window():
    s = fr.summarize(run_samples(), settle_s=0.0, hz=100)
    assert s["cpu_pct"]["host"] == pytest.approx(10.0)
    assert s["cpu_pct"]["web"] == pytest.approx(20.0)
    assert s["cpu_pct"]["total"] == pytest.approx(30.0)


def test_summary_growth_is_mb_per_minute():
    s = fr.summarize(run_samples(), settle_s=0.0, hz=100)
    assert s["growth_mb_per_min"]["total"] == pytest.approx(6.0)  # +0.1 MB/s
    assert s["growth_mb_per_min"]["web"] == pytest.approx(0.0)


def test_summary_can_stop_before_the_end_of_the_run():
    s = fr.summarize(run_samples(), settle_s=5.0, hz=100, until=15.0)
    assert s["window"]["seconds"] == pytest.approx(10.0)
    assert s["pss_mb"]["total"]["max"] == pytest.approx(351.5 + 0.0)  # host at 15 s = 101.5


def test_summary_needs_samples_after_the_settle_time():
    with pytest.raises(ValueError, match="no samples"):
        fr.summarize(run_samples(), settle_s=99.0, hz=100)


def test_flatten_gives_dotted_names_of_scalars_only():
    flat = fr.flatten(fr.summarize(run_samples(), settle_s=0.0, hz=100))
    assert flat["pss_mb.total.mean"] == pytest.approx(351.5)
    assert flat["pss_mb.by_role.web.mean"] == pytest.approx(250.0)
    assert flat["cpu_pct.total"] == pytest.approx(30.0)
    assert flat["processes.web#2.pss_mb.mean"] == pytest.approx(50.0)
    assert all(isinstance(v, float) for v in flat.values())


def test_parse_fail_on_accepts_percent_and_absolute_forms():
    assert fr.parse_fail_on(["pss_mb.total.mean=5%"]) == {"pss_mb.total.mean": ("pct", 5.0)}
    assert fr.parse_fail_on(["cpu_pct.total=+2.5"]) == {"cpu_pct.total": ("abs", 2.5)}
    with pytest.raises(ValueError, match="METRIC=TOL"):
        fr.parse_fail_on(["nonsense"])


def test_compare_flags_only_named_metrics_beyond_tolerance_as_regressions():
    a = {"pss_mb.total.mean": 100.0, "cpu_pct.total": 10.0}
    b = {"pss_mb.total.mean": 104.0, "cpu_pct.total": 20.0}
    rows = fr.compare(a, b, {"pss_mb.total.mean": ("pct", 5.0)})
    by = {r.name: r for r in rows}
    assert by["pss_mb.total.mean"].delta == pytest.approx(4.0)
    assert by["pss_mb.total.mean"].pct == pytest.approx(4.0)
    assert not by["pss_mb.total.mean"].regressed  # within 5%
    assert not by["cpu_pct.total"].regressed  # not named, so only reported
    rows = fr.compare(a, b, {"cpu_pct.total": ("pct", 5.0)})
    assert {r.name for r in rows if r.regressed} == {"cpu_pct.total"}


def test_compare_improvements_never_regress_and_absolute_tolerance_applies():
    a = {"x": 10.0}
    assert not fr.compare(a, {"x": 1.0}, {"x": ("pct", 0.0)})[0].regressed
    assert fr.compare(a, {"x": 13.0}, {"x": ("abs", 2.0)})[0].regressed
    assert not fr.compare(a, {"x": 12.0}, {"x": ("abs", 2.0)})[0].regressed


def test_compare_reports_metrics_present_on_one_side_only_and_fails_a_missing_named_one():
    rows = fr.compare({"a": 1.0}, {"b": 2.0}, {})
    assert {r.name for r in rows} == {"a", "b"}
    with pytest.raises(KeyError, match="nope"):
        fr.compare({"a": 1.0}, {"a": 1.0}, {"nope": ("pct", 1.0)})


def test_spread_is_relative_range_over_mean_per_metric():
    runs = [{"m": 100.0, "z": 0.0}, {"m": 104.0, "z": 0.0}, {"m": 102.0, "z": 0.0}]
    sp = fr.spread(runs)
    assert sp["m"].mean == pytest.approx(102.0)
    assert sp["m"].rel_range_pct == pytest.approx(100 * 4 / 102)
    assert sp["z"].rel_range_pct == 0.0


def test_load_and_flatten_reads_a_written_artifact(tmp_path: Path):
    p = tmp_path / "run.json"
    p.write_text(
        json.dumps(
            {
                "summary": fr.summarize(run_samples(), 0.0, 100),
                "schema": fr.SCHEMA,
                "read": {"ticks": 1, "skipped": 0},
            }
        )
    )
    assert fr.load_flat(p)["cpu_pct.total"] == pytest.approx(30.0)


def test_footprint_adds_swapped_pages_back_so_reclaim_does_not_hide_memory():
    resident = fp.ProcSample("host", "host", 0, 1, 0, 50 * MB, 40 * MB, 0, 0, swap=30 * MB)
    s = fr.summarize([fp.Sample(0.0, {1: resident}), fp.Sample(1.0, {1: resident})], 0.0, 100)
    assert s["pss_mb"]["total"]["mean"] == pytest.approx(50.0)
    assert s["footprint_mb"]["total"]["mean"] == pytest.approx(80.0)  # PSS + SwapPss
    assert s["footprint_mb"]["by_role"]["host"]["mean"] == pytest.approx(80.0)
    assert s["swap_mb_total"]["mean"] == pytest.approx(30.0)


def test_anon_memory_is_the_part_that_page_cache_reclaim_cannot_remove():
    p = fp.ProcSample(
        "web",
        "web",
        0,
        1,
        0,
        90 * MB,
        60 * MB,
        0,
        0,
        swap=10 * MB,
        pss_anon=40 * MB,
        pss_file=50 * MB,
    )
    s = fr.summarize([fp.Sample(0.0, {1: p}), fp.Sample(1.0, {1: p})], 0.0, 100)
    assert s["anon_mb"]["total"]["mean"] == pytest.approx(50.0)  # Pss_Anon + SwapPss
    assert s["anon_mb"]["by_role"]["web"]["mean"] == pytest.approx(50.0)
    assert s["file_mb"]["total"]["mean"] == pytest.approx(50.0)  # Pss_File: libraries, fonts, ...


def test_run_peak_covers_the_whole_run_not_only_the_settled_window():
    s = fr.summarize(run_samples(), settle_s=20.0, hz=100)
    assert s["run_peak_pss_mb"] == pytest.approx(353.0)  # host 103 at t=30 + 250
    assert s["run_peak_t"] == pytest.approx(30.0)


def _artifact(tmp_path: Path, **over: object) -> Path:
    doc: dict[str, object] = {
        "summary": fr.summarize(run_samples(), 0.0, 100),
        "error": None,
        "leftover_pids": [],
        "schema": fr.SCHEMA,
        "scenario": "x",
        "read": {"ticks": 10, "skipped": 0},
    }
    doc.update(over)
    p = tmp_path / "a.json"
    p.write_text(json.dumps(doc))
    return p


@pytest.mark.parametrize(
    ("over", "word"),
    [
        ({"error": "TimeoutError: x"}, "error"),
        ({"summary_error": "no samples"}, "summary_error"),
        ({"leftover_pids": [42]}, "leftover"),
        ({"summary": None}, "no summary"),
        ({"undisturbed": False}, "undisturbed"),
        ({"schema": 1}, "schema"),
        ({"read": None}, "read"),
    ],
)
def test_a_failed_or_partial_artifact_is_rejected_by_load_flat(tmp_path: Path, over, word):
    with pytest.raises(fr.ArtifactError, match=word):
        fr.load_flat(_artifact(tmp_path, **over))


def test_schema_3_changed_only_the_transitions_so_schema_2_baselines_still_compare(
    tmp_path: Path,
):
    assert fr.SCHEMA == 3
    assert fr.load_flat(_artifact(tmp_path, schema=2))


def test_load_flat_drops_pids_and_per_index_roles_so_runs_compare_by_what_they_measured(
    tmp_path: Path,
):
    flat = fr.load_flat(_artifact(tmp_path))
    assert not [k for k in flat if k.endswith(".pid")]
    assert not [k for k in flat if "#" in k]
    assert "processes.web.pss_mb.mean" in flat  # the first process of a role stays


def test_headline_default_metric_is_anon_not_pss():
    assert fr.DEFAULT_FAIL_ON == {"anon_mb.total.mean": ("pct", 15.0)}


def test_percent_change_of_a_negative_baseline_keeps_its_sign():
    rows = fr.compare({"g": -1.0}, {"g": 1.0}, {"g": ("pct", 10.0)})
    assert rows[0].pct == pytest.approx(200.0)
    assert rows[0].regressed  # grew from -1 to +1


def test_shared_memory_has_its_own_line_so_anon_file_and_shmem_add_up_to_pss():
    p = fp.ProcSample(
        "web", "web", 0, 1, 0, 90 * MB, 60 * MB, 0, 0, pss_anon=40 * MB, pss_file=30 * MB,
        pss_shmem=20 * MB,
    )  # fmt: skip
    s = fr.summarize([fp.Sample(0.0, {1: p}), fp.Sample(1.0, {1: p})], 0.0, 100)
    assert s["shmem_mb"]["total"]["mean"] == pytest.approx(20.0)
    t = s["pss_mb"]["total"]["mean"]
    assert t == pytest.approx(
        s["anon_mb"]["total"]["mean"]
        + s["file_mb"]["total"]["mean"]
        + s["shmem_mb"]["total"]["mean"]
    )


def _runs(tmp_path: Path, values: list[float], scenario: str = "x") -> list[Path]:
    tmp_path.mkdir(exist_ok=True)
    out = []
    for i, v in enumerate(values):
        p = tmp_path / f"r{i}.json"
        doc = {
            "summary": {"anon_mb": {"total": {"mean": v}}},
            "error": None,
            "leftover_pids": [],
            "schema": fr.SCHEMA,
            "scenario": scenario,
            "read": {"ticks": 10, "skipped": 0},
        }
        p.write_text(json.dumps(doc))
        out.append(p)
    return out


def test_compare_sets_uses_the_mean_of_each_side_and_reports_each_sides_spread(tmp_path: Path):
    a = _runs(tmp_path / "a", [100.0, 110.0, 105.0])
    b = _runs(tmp_path / "b", [130.0, 140.0, 135.0])
    res = fr.compare_sets(a, b, fr.DEFAULT_FAIL_ON, min_repeats=3)
    row = next(r for r in res.rows if r.name == "anon_mb.total.mean")
    assert row.a == pytest.approx(105.0)
    assert row.b == pytest.approx(135.0)
    assert row.regressed  # +28 % > 15 %
    assert res.spread_a["anon_mb.total.mean"].rel_range_pct == pytest.approx(100 * 10 / 105)


@pytest.mark.parametrize(
    ("key", "a_value", "b_value"),
    [
        ("window_size", {"config": {"window_size": [1280, 720]}}, {"config": {"window_size": [2560, 1440]}}),
        ("monitor", {"monitor": {"name": "DP-1"}}, {"monitor": {"name": "HDMI-A-1"}}),
    ],
)  # fmt: skip
def test_compare_sets_warns_when_window_size_or_monitor_differ(
    tmp_path: Path, key: str, a_value: dict, b_value: dict
):
    def with_(paths: list[Path], extra: dict) -> list[Path]:
        for p in paths:
            p.write_text(json.dumps({**json.loads(p.read_text()), **extra}))
        return paths

    a = with_(_runs(tmp_path / "a", [100.0] * 3), a_value)
    b = with_(_runs(tmp_path / "b", [100.0] * 3), b_value)
    res = fr.compare_sets(a, b, fr.DEFAULT_FAIL_ON)
    assert any(key in w for w in res.warnings)
    assert not any(key in w for w in fr.compare_sets(a, a, fr.DEFAULT_FAIL_ON).warnings)


def test_compare_sets_refuses_fewer_than_min_repeats(tmp_path: Path):
    a = _runs(tmp_path, [100.0])
    with pytest.raises(fr.ArtifactError, match="3 repeats"):
        fr.compare_sets(a, a, fr.DEFAULT_FAIL_ON, min_repeats=3)


def test_identical_sets_do_not_regress(tmp_path: Path):
    a = _runs(tmp_path, [100.0, 120.0, 110.0])
    res = fr.compare_sets(a, a, fr.DEFAULT_FAIL_ON, min_repeats=3)
    assert not any(r.regressed for r in res.rows)


def test_compare_sets_warns_when_a_sides_spread_exceeds_the_tolerance(tmp_path: Path):
    a = _runs(tmp_path, [100.0, 150.0, 120.0])
    res = fr.compare_sets(a, a, fr.DEFAULT_FAIL_ON, min_repeats=3)
    assert any("anon_mb.total.mean" in w and "spread" in w for w in res.warnings)


def test_high_load_at_run_time_is_reported(tmp_path: Path):
    p = tmp_path / "x.json"
    p.write_text(
        json.dumps(
            {
                "summary": {"anon_mb": {"total": {"mean": 1.0}}},
                "error": None,
                "leftover_pids": [],
                "schema": fr.SCHEMA,
                "read": {},
                "machine": {"cpus": 24, "before": {"loadavg": [9.0, 8.0, 7.0]}},
            }
        )
    )
    assert "load" in fr.load_warning(p)
    assert fr.load_warning(_runs(tmp_path, [1.0])[0]) == ""


def test_format_set_shows_each_sides_spread_and_marks_regressions(tmp_path: Path):
    a = _runs(tmp_path / "a", [100.0, 110.0, 105.0])
    b = _runs(tmp_path / "b", [130.0, 140.0, 135.0])
    text = fr.format_set(fr.compare_sets(a, b, fr.DEFAULT_FAIL_ON), "anon_mb")
    assert "anon_mb.total.mean" in text and "REGRESSED" in text
    assert "A spr%" in text and "9.5" in text  # (110-100)/105


def test_format_set_shows_means_not_every_statistic_by_default(tmp_path: Path):
    a = _runs(tmp_path / "a", [100.0, 110.0, 105.0])
    text = fr.format_set(fr.compare_sets(a, a, fr.DEFAULT_FAIL_ON))
    assert "anon_mb.total.mean" in text
    assert ".median" not in text and ".max" not in text


def test_a_set_mixing_scenarios_is_refused_by_spread_and_compare(tmp_path: Path):
    mixed = _runs(tmp_path / "a", [100.0, 101.0], "idle") + _runs(
        tmp_path / "b", [100.0], "capture"
    )
    with pytest.raises(fr.ArtifactError, match="mixes scenarios"):
        fr.load_set(mixed)
    with pytest.raises(fr.ArtifactError, match="mixes scenarios"):
        fr.compare_sets(mixed, mixed, fr.DEFAULT_FAIL_ON, min_repeats=1)


def test_anon_with_swap_plus_file_plus_shmem_is_pss_plus_swap_which_is_footprint():
    p = fp.ProcSample(
        "web", "web", 0, 1, 0, 90 * MB, 60 * MB, 0, 0, swap=25 * MB, pss_anon=40 * MB,
        pss_file=30 * MB, pss_shmem=20 * MB,
    )  # fmt: skip
    s = fr.summarize([fp.Sample(0.0, {1: p}), fp.Sample(1.0, {1: p})], 0.0, 100)
    anon, file, shm = (s[k]["total"]["mean"] for k in ("anon_mb", "file_mb", "shmem_mb"))
    assert anon == pytest.approx(65.0)  # Pss_Anon 40 + SwapPss 25 (swapped shmem counts here)
    assert anon + file + shm == pytest.approx(s["footprint_mb"]["total"]["mean"])
    assert anon + file + shm == pytest.approx(s["pss_mb"]["total"]["mean"] + 25.0)


def test_bad_usage_exits_2_with_a_message_and_only_a_real_regression_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    from tools import footprint as f

    a = [str(p) for p in _runs(tmp_path / "a", [100.0, 100.0, 100.0])]
    b = [str(p) for p in _runs(tmp_path / "b", [150.0, 150.0, 150.0])]
    base = ["compare", "--base", *a, "--new"]
    assert f.main([*base, *a]) == 0
    assert f.main([*base, *b]) == 1  # +50 % > 15 %
    assert f.main([*base, *b, "--fail-on", "no.such.metric=5%"]) == 2
    assert "no.such.metric" in capsys.readouterr().err
    assert f.main([*base, *b, "--fail-on", "nonsense"]) == 2
    assert "METRIC=TOL" in capsys.readouterr().err


def test_lazyfree_is_reported_and_anon_net_removes_it_from_anon():
    p = fp.ProcSample(
        "host", "h", 0, 1, 0, 90 * MB, 60 * MB, 0, 0, swap=10 * MB, pss_anon=70 * MB,
        pss_file=20 * MB, lazyfree=15 * MB,
    )  # fmt: skip
    s = fr.summarize([fp.Sample(0.0, {1: p}), fp.Sample(1.0, {1: p})], 0.0, 100)
    assert s["anon_mb"]["total"]["mean"] == pytest.approx(80.0)  # 70 + 10 swapped
    assert s["lazyfree_mb"]["total"]["mean"] == pytest.approx(15.0)
    assert s["anon_net_mb"]["total"]["mean"] == pytest.approx(65.0)
    assert s["anon_net_mb"]["by_role"]["host"]["mean"] == pytest.approx(65.0)


def test_a_missing_artifact_is_a_usage_error_not_a_regression(tmp_path: Path, capsys):
    from tools import footprint as f

    ok = [str(p) for p in _runs(tmp_path / "a", [100.0, 100.0, 100.0])]
    gone = str(tmp_path / "nope.json")
    assert f.main(["compare", "--base", *ok, "--new", gone, *ok[1:]]) == 2
    assert "nope.json" in capsys.readouterr().err
    assert f.main(["spread", gone]) == 2
    assert "nope.json" in capsys.readouterr().err


def test_different_scenarios_on_the_two_sides_are_refused_unless_allowed(tmp_path: Path):
    idle = _runs(tmp_path / "i", [100.0, 100.0, 100.0], "idle")
    cap = _runs(tmp_path / "c", [100.0, 100.0, 100.0], "capture")
    with pytest.raises(fr.ArtifactError, match="different scenarios"):
        fr.compare_sets(idle, cap, fr.DEFAULT_FAIL_ON)
    res = fr.compare_sets(idle, cap, fr.DEFAULT_FAIL_ON, allow_different_scenarios=True)
    assert any("different scenarios" in w for w in res.warnings)


def test_the_cli_exposes_the_allow_flag(tmp_path: Path):
    from tools import footprint as f

    idle = [str(p) for p in _runs(tmp_path / "i", [100.0] * 3, "idle")]
    cap = [str(p) for p in _runs(tmp_path / "c", [100.0] * 3, "capture")]
    assert f.main(["compare", "--base", *idle, "--new", *cap]) == 2
    assert f.main(["compare", "--base", *idle, "--new", *cap, "--allow-different-scenarios"]) == 0


def _with_regime(path: Path, regime: dict) -> Path:
    doc = json.loads(path.read_text())
    doc["machine"] = {"cpus": 24, "before": {"loadavg": [0.2, 0.2, 0.2]}, "memory": regime}
    path.write_text(json.dumps(doc))
    return path


def test_compare_warns_when_the_two_sides_were_taken_in_different_memory_regimes(tmp_path: Path):
    quiet = {"swapping": False, "pswp_per_s": 0.0, "psi_some_avg10_max": 0.0}
    busy = {"swapping": True, "pswp_per_s": 900.0, "psi_some_avg10_max": 7.0}
    a = [_with_regime(p, quiet) for p in _runs(tmp_path / "a", [100.0] * 3)]
    b = [_with_regime(p, busy) for p in _runs(tmp_path / "b", [100.0] * 3)]
    res = fr.compare_sets(a, b, fr.DEFAULT_FAIL_ON)
    assert any("memory regime" in w for w in res.warnings)
    same = fr.compare_sets(a, a, fr.DEFAULT_FAIL_ON)
    assert not any("memory regime" in w for w in same.warnings)
    assert "swapping" in fr.load_warning(b[0])
