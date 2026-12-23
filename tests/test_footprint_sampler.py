"""tools.footprint_sampler: a sampling tick over a fake /proc, and what makes a run fail."""

from pathlib import Path

import pytest

from tools import footprint_sampler as fs

ROLLUP = (
    "x-y ---p 0 00:00 0 [rollup]\nRss: 2048 kB\nPss: 1024 kB\nPss_Anon: 512 kB\n"
    "Pss_File: 400 kB\nPss_Shmem: 112 kB\nPrivate_Clean: 100 kB\nPrivate_Dirty: 500 kB\n"
    "SwapPss: 64 kB\n"
)


def add(proc: Path, pid: int, ppid: int, comm: str, *, readable: bool = True) -> None:
    d = proc / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "stat").write_text(f"{pid} ({comm}) S {ppid} 0 0 0 -1 0 0 0 0 0 10 5 0 0 20 0 3 0 1 0 0\n")
    (d / "status").write_text("voluntary_ctxt_switches:\t1\nnonvoluntary_ctxt_switches:\t2\n")
    (d / "cmdline").write_bytes(b"x")
    if readable:
        (d / "smaps_rollup").write_text(ROLLUP)


def remove(proc: Path, pid: int) -> None:
    for f in (proc / str(pid)).iterdir():
        f.unlink()
    (proc / str(pid)).rmdir()


@pytest.fixture
def proc(tmp_path: Path) -> Path:
    add(tmp_path, 100, 1, "python")
    add(tmp_path, 101, 100, "WebKitWebProces")
    add(tmp_path, 102, 100, "WebKitNetworkPr")
    return tmp_path


def test_a_tick_samples_every_process_of_the_tree(proc: Path):
    s = fs.TreeSampler(100, proc)
    s.tick(1.0)
    assert sorted(s.samples[0].procs) == [100, 101, 102]
    assert s.samples[0].procs[101].role == "web"
    assert s.samples[0].procs[100].swap == 64 * 1024
    assert s.skipped == 0 and s.ticks == 1


def test_the_root_exiting_fails_the_run(proc: Path):
    s = fs.TreeSampler(100, proc)
    s.tick(1.0)
    for p in (102, 101, 100):
        remove(proc, p)
    with pytest.raises(fs.RunFailed, match="host process exited"):
        s.tick(2.0)


def test_a_web_or_network_process_vanishing_mid_run_fails_the_run(proc: Path):
    s = fs.TreeSampler(100, proc)
    s.tick(1.0)
    remove(proc, 101)
    with pytest.raises(fs.RunFailed, match=r"web.*exited"):
        s.tick(2.0)


def test_a_helper_that_comes_and_goes_is_not_a_failure(proc: Path):
    s = fs.TreeSampler(100, proc)
    add(proc, 103, 100, "gst-plugin-scan")
    s.tick(1.0)
    remove(proc, 103)
    s.tick(2.0)
    assert len(s.samples) == 2


def test_an_unreadable_core_process_skips_the_whole_sample_instead_of_dipping_the_total(proc: Path):
    s = fs.TreeSampler(100, proc)
    s.tick(1.0)
    (proc / "101" / "smaps_rollup").unlink()
    s.tick(2.0)
    assert len(s.samples) == 1  # the half-read sample is not recorded
    assert s.skipped == 1
    (proc / "101" / "smaps_rollup").write_text(ROLLUP)
    s.tick(3.0)
    assert len(s.samples) == 2


def test_too_many_skipped_samples_fail_the_run(proc: Path):
    s = fs.TreeSampler(100, proc, max_skip_fraction=0.1)
    for t in range(20):
        s.tick(float(t))
    (proc / "101" / "smaps_rollup").unlink()
    with pytest.raises(fs.RunFailed, match="could not be read"):
        for t in range(20, 30):
            s.tick(float(t))


def test_seen_pids_accumulate_for_the_stop_ladder(proc: Path):
    s = fs.TreeSampler(100, proc)
    add(proc, 103, 100, "helper")
    s.tick(1.0)
    remove(proc, 103)
    s.tick(2.0)
    assert set(s.seen) == {100, 101, 102, 103}
    assert s.seen[101] == 1  # field 22 of /proc/<pid>/stat, the process start time


def test_a_core_process_unreadable_from_the_very_first_tick_still_skips_that_sample(proc: Path):
    (proc / "101" / "smaps_rollup").unlink()
    s = fs.TreeSampler(100, proc)
    s.tick(1.0)
    assert s.samples == [] and s.skipped == 1
