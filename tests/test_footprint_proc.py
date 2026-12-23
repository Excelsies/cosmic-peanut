"""tools.footprint_proc: /proc parsing, mapping classes, process tree, series summaries."""

from pathlib import Path

import pytest

from tools import footprint_proc as fp

ROLLUP = """\
563d395b0000-7ffeb7865000 ---p 00000000 00:00 0                          [rollup]
Rss:               20480 kB
Pss:               10240 kB
Pss_Dirty:          6000 kB
Pss_Anon:           6000 kB
Pss_File:           3000 kB
Pss_Shmem:          1240 kB
Shared_Clean:       8000 kB
Shared_Dirty:       2000 kB
Private_Clean:      3000 kB
Private_Dirty:      7480 kB
Anonymous:          9000 kB
Swap:                  0 kB
SwapPss:               0 kB
"""

SMAPS = """\
00400000-00500000 r-xp 00000000 08:01 100   /usr/lib/libfoo.so.1
Size:               1024 kB
Rss:                 512 kB
Pss:                 256 kB
Private_Clean:       100 kB
Private_Dirty:         0 kB
Swap:                  0 kB
01000000-01100000 rw-p 00000000 00:00 0                                  [heap]
Size:               1024 kB
Rss:                 900 kB
Pss:                 900 kB
Private_Clean:         0 kB
Private_Dirty:       900 kB
Swap:                  0 kB
7f0000000000-7f0000001000 ---p 00000000 00:00 0
Size:                  4 kB
Rss:                   0 kB
Pss:                   0 kB
Private_Clean:         0 kB
Private_Dirty:         0 kB
Swap:                  0 kB
7f0000001000-7f0000801000 rw-p 00000000 00:00 0
Size:               8192 kB
Rss:                  64 kB
Pss:                  64 kB
Private_Clean:         0 kB
Private_Dirty:        64 kB
Swap:                  0 kB
7f1000000000-7f1000400000 rw-p 00000000 00:00 0
Size:               4096 kB
Rss:                4096 kB
Pss:                4096 kB
Private_Clean:         0 kB
Private_Dirty:      4096 kB
Swap:                  0 kB
7f2000000000-7f2000100000 rw-s 00000000 00:01 55   /dev/shm/WK2SharedMemory (deleted)
Size:               1024 kB
Rss:                1024 kB
Pss:                 512 kB
Private_Clean:         0 kB
Private_Dirty:         0 kB
Swap:                  0 kB
7f3000000000-7f3000100000 rw-s 00000000 00:05 12   /dev/nvidia0
Size:               1024 kB
Rss:                 128 kB
Pss:                 128 kB
Private_Clean:         0 kB
Private_Dirty:       128 kB
Swap:                  0 kB
7f4000000000-7f4000200000 r-xp 00000000 08:01 7   /usr/lib/libnvidia-eglcore.so.580
Size:               2048 kB
Rss:                2048 kB
Pss:                2048 kB
Private_Clean:      2048 kB
Private_Dirty:         0 kB
Swap:                  0 kB
7f5000000000-7f5000100000 r--p 00000000 08:01 9   /usr/share/fonts/x.ttf
Size:               1024 kB
Rss:                1024 kB
Pss:                 300 kB
Private_Clean:       100 kB
Private_Dirty:         0 kB
Swap:                  0 kB
7ffc00000000-7ffc00021000 rw-p 00000000 00:00 0                          [stack]
Size:                132 kB
Rss:                  20 kB
Pss:                  20 kB
Private_Clean:         0 kB
Private_Dirty:        20 kB
Swap:                  0 kB
"""

STAT = (
    "4242 (Web (Content)) S 4200 4200 4200 0 -1 4194560 21510 0 0 0 1234 567 0 0 20 0 21 0 "
    "991 3546828800 69546 18446744073709551615 1 1 0 0 0 0 0 4096 0 0 0 0 17 5 0 0 0 0 0\n"
)

PMON = """\
# gpu         pid   type     fb   ccpm    command
# Idx           #    C/G     MB     MB    name
    0    1530129   C+G     27      0    python3
    0    2091884     C   9822      0    llama-server
    0    3000001     G    210      0    WebKitWebProces
    0    3000002     G      -      -    WebKitNetworkPr
"""


def test_rollup_converts_kb_to_bytes_and_derives_uss():
    r = fp.parse_rollup(ROLLUP)
    assert r.rss == 20480 * 1024
    assert r.pss == 10240 * 1024
    assert r.uss == (3000 + 7480) * 1024  # Private_Clean + Private_Dirty
    assert r.pss_anon == 6000 * 1024
    assert r.pss_shmem == 1240 * 1024


def test_rollup_missing_pss_is_an_error():
    with pytest.raises(ValueError, match="Pss"):
        fp.parse_rollup("Rss: 10 kB\n")


def test_smaps_yields_one_mapping_per_header():
    maps = fp.parse_smaps(SMAPS)
    assert len(maps) == 10
    assert maps[0].path == "/usr/lib/libfoo.so.1"
    assert maps[0].perms == "r-xp"
    assert maps[0].pss == 256 * 1024
    assert maps[1].path == "[heap]"
    assert maps[3].path == ""  # anonymous


def test_classes_split_pss_by_what_the_mapping_is():
    by_class = fp.pss_by_class(fp.parse_smaps(SMAPS))
    kb = 1024
    assert by_class["lib_file"] == 256 * kb
    assert by_class["anon_heap"] == (900 + 4096) * kb  # [heap] + anonymous 4 MiB
    assert by_class["thread_stack"] == 64 * kb  # 8 MiB anonymous rw, after a guard page
    assert by_class["shm"] == 512 * kb
    assert by_class["gpu_device"] == 128 * kb
    assert by_class["gpu_lib"] == 2048 * kb
    assert by_class["file_other"] == 300 * kb
    assert by_class["main_stack"] == 20 * kb


def test_class_totals_add_up_to_the_pss_of_all_mappings():
    maps = fp.parse_smaps(SMAPS)
    assert sum(fp.pss_by_class(maps).values()) == sum(m.pss for m in maps)


def test_stat_handles_spaces_and_parens_in_comm():
    s = fp.parse_stat(STAT)
    assert s.comm == "Web (Content)"
    assert s.ppid == 4200
    assert s.ticks == 1234 + 567
    assert s.threads == 21


def test_pmon_gives_framebuffer_mb_per_pid_and_skips_dashes():
    assert fp.parse_pmon(PMON) == {
        1530129: 27,
        2091884: 9822,
        3000001: 210,
    }


@pytest.mark.parametrize(
    ("comm", "role"),
    [
        ("python", "host"),
        ("WebKitWebProces", "web"),
        ("WebKitNetworkPr", "network"),
        ("WebKitGPUProces", "gpu"),
        ("bwrap", "sandbox"),
        ("xdg-dbus-proxy", "dbus_proxy"),
        ("gst-plugin-scan", "other"),
    ],
)
def test_role_from_comm(comm: str, role: str):
    assert fp.role_of(comm, is_root=comm == "python") == role


def write_proc(proc: Path, pid: int, ppid: int, comm: str, cmdline: str = ""):
    d = proc / str(pid)
    d.mkdir(parents=True)
    (d / "stat").write_text(f"{pid} ({comm}) S {ppid} 0 0 0 -1 0 0 0 0 0 10 5 0 0 20 0 3 0 1 0 0\n")
    (d / "cmdline").write_bytes(cmdline.replace(" ", "\0").encode())


def test_descendants_follow_ppid_links_and_exclude_unrelated(tmp_path: Path):
    write_proc(tmp_path, 100, 1, "python")
    write_proc(tmp_path, 101, 100, "bwrap")
    write_proc(tmp_path, 102, 101, "WebKitWebProces")  # grandchild
    write_proc(tmp_path, 103, 102, "gst")  # great-grandchild
    write_proc(tmp_path, 200, 1, "other")
    write_proc(tmp_path, 201, 200, "other-child")
    (tmp_path / "self").mkdir()  # non-numeric entries are ignored
    assert fp.descendants(100, tmp_path) == [100, 101, 102, 103]


def test_descendants_of_a_dead_root_is_empty(tmp_path: Path):
    write_proc(tmp_path, 200, 1, "other")
    assert fp.descendants(100, tmp_path) == []


def test_thread_ticks_reads_every_task(tmp_path: Path):
    for tid, comm, ticks in ((100, "python", 7), (101, "tidalviz-asyncio", 30)):
        t = tmp_path / "100" / "task" / str(tid)
        t.mkdir(parents=True)
        (t / "stat").write_text(
            f"{tid} ({comm}) S 1 0 0 0 -1 0 0 0 0 0 {ticks} 0 0 0 20 0 2 0 1 0 0\n"
        )
    assert fp.thread_ticks(100, tmp_path) == {100: ("python", 7), 101: ("tidalviz-asyncio", 30)}


def test_slope_per_minute_of_a_line():
    ts = [0.0, 30.0, 60.0, 90.0]
    ys = [100.0, 101.0, 102.0, 103.0]  # +1 per 30 s
    assert fp.slope_per_min(ts, ys) == pytest.approx(2.0)


def test_slope_of_a_flat_series_is_zero_and_of_one_point_is_zero():
    assert fp.slope_per_min([0, 1, 2], [5, 5, 5]) == pytest.approx(0.0)
    assert fp.slope_per_min([0], [5]) == 0.0


def test_cpu_seconds_and_percent_over_a_window_per_pid_and_total():
    # two pids, ticks at t = 0, 10, 20 s; CLK_TCK 100
    samples = [
        fp.Sample(0.0, {1: _ps(role="host", ticks=100), 2: _ps(role="web", ticks=0)}),
        fp.Sample(10.0, {1: _ps(role="host", ticks=200), 2: _ps(role="web", ticks=50)}),
        fp.Sample(20.0, {1: _ps(role="host", ticks=300), 2: _ps(role="web", ticks=150)}),
    ]
    cpu = fp.cpu_over(samples, start=0.0, hz=100)
    assert cpu["host"] == pytest.approx(2.0)  # 200 ticks / 100
    assert cpu["web"] == pytest.approx(1.5)
    assert fp.cpu_over(samples, start=10.0, hz=100)["host"] == pytest.approx(1.0)


def test_process_appearing_mid_window_counts_from_its_first_sample():
    samples = [
        fp.Sample(0.0, {1: _ps(role="host", ticks=0)}),
        fp.Sample(10.0, {1: _ps(role="host", ticks=100), 5: _ps(role="web", ticks=40)}),
        fp.Sample(20.0, {1: _ps(role="host", ticks=200), 5: _ps(role="web", ticks=90)}),
    ]
    assert fp.cpu_over(samples, start=0.0, hz=100)["web"] == pytest.approx(0.5)


def test_total_series_sums_pss_of_live_pids_per_sample():
    samples = [
        fp.Sample(0.0, {1: _ps(role="host", pss=100)}),
        fp.Sample(1.0, {1: _ps(role="host", pss=110), 2: _ps(role="web", pss=50)}),
    ]
    assert fp.series(samples, "pss") == [100, 160]
    assert fp.series(samples, "pss", role="web") == [0, 50]


def _ps(*, role: str, ticks: int = 0, pss: int = 0) -> fp.ProcSample:
    return fp.ProcSample(
        role=role, comm=role, ticks=ticks, threads=1, rss=pss, pss=pss, uss=pss, vol=0, invol=0
    )


def test_read_proc_keeps_swapped_pss_next_to_resident_pss(tmp_path: Path):
    write_proc(tmp_path, 100, 1, "python")
    d = tmp_path / "100"
    (d / "status").write_text("voluntary_ctxt_switches:\t1\nnonvoluntary_ctxt_switches:\t2\n")
    (d / "smaps_rollup").write_text(
        ROLLUP.replace("SwapPss:               0 kB", "SwapPss:            4096 kB")
    )
    p = fp.read_proc(100, 100, tmp_path)
    assert p is not None
    assert p.swap == 4096 * 1024
    assert p.pss == 10240 * 1024


def test_swapped_pss_is_kept_per_class_next_to_resident_pss():
    text = (
        "01000000-01100000 rw-p 00000000 00:00 0                                  [heap]\n"
        "Size:               1024 kB\nRss:                 100 kB\nPss:                 100 kB\n"
        "Private_Clean:         0 kB\nPrivate_Dirty:       100 kB\nSwapPss:             700 kB\n"
    )
    maps = fp.parse_smaps(text)
    assert maps[0].swap == 700 * 1024
    assert fp.swap_by_class(maps) == {"anon_heap": 700 * 1024}


ROLLUP_LAZY = ROLLUP + (
    "Pss_Dirty:          6000 kB\nLazyFree:           2048 kB\nAnonHugePages:      4096 kB\n"
    "Swap:               9000 kB\n"
)


def test_rollup_keeps_lazyfree_anonymous_hugepages_dirty_and_plain_swap():
    r = fp.parse_rollup(ROLLUP_LAZY)
    assert r.lazyfree == 2048 * 1024
    assert r.anonymous == 9000 * 1024  # the Anonymous line of the fixture
    assert r.anon_huge == 4096 * 1024
    assert r.pss_dirty == 6000 * 1024
    assert r.swap == 9000 * 1024


def test_read_proc_carries_the_new_fields_into_the_sample(tmp_path: Path):
    write_proc(tmp_path, 100, 1, "python")
    d = tmp_path / "100"
    (d / "status").write_text("voluntary_ctxt_switches:\t1\nnonvoluntary_ctxt_switches:\t2\n")
    (d / "smaps_rollup").write_text(ROLLUP_LAZY)
    p = fp.read_proc(100, 100, tmp_path)
    assert p is not None
    assert (p.lazyfree, p.anon_huge, p.pss_dirty) == (2048 * 1024, 4096 * 1024, 6000 * 1024)
