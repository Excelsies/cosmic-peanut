"""tools.footprint_sys: system memory context and the cgroup reclaim helper (fake /proc, /sys)."""

import errno
from pathlib import Path

import pytest

from tools import footprint_sys as fs

MEMINFO = "MemTotal: 32000000 kB\nMemAvailable: 20000000 kB\nSwapTotal: 8000000 kB\nSwapFree: 6000000 kB\n"
PSI = (
    "some avg10=1.50 avg60=0.50 avg300=0.10 total=100\n"
    "full avg10=0.25 avg60=0.10 avg300=0.00 total=50\n"
)
VMSTAT = "nr_free_pages 1\npswpin 100\npswpout 1000\n"
SWAPS = "Filename Type Size Used Priority\n/dev/zram0 partition 8000000 2000000 100\n"
MM_STAT = "1048576000 524288000 550000000 0 2000000000 10 20 30 40\n"


def fake(tmp_path: Path, vmstat: str = VMSTAT) -> tuple[Path, Path]:
    proc, sysd = tmp_path / "proc", tmp_path / "sys"
    (proc / "pressure").mkdir(parents=True)
    (proc / "meminfo").write_text(MEMINFO)
    (proc / "pressure" / "memory").write_text(PSI)
    (proc / "vmstat").write_text(vmstat)
    (proc / "swaps").write_text(SWAPS)
    (sysd / "block" / "zram0").mkdir(parents=True)
    (sysd / "block" / "zram0" / "mm_stat").write_text(MM_STAT)
    return proc, sysd


def test_system_memory_reads_meminfo_pressure_swap_counters_and_zram(tmp_path: Path):
    m = fs.system_memory(*fake(tmp_path))
    assert m["mem_available_mb"] == pytest.approx(20000000 / 1024)
    assert m["swap_free_mb"] == pytest.approx(6000000 / 1024)
    assert m["psi_some_avg10"] == 1.5 and m["psi_full_avg10"] == 0.25
    assert (m["pswpin"], m["pswpout"]) == (100, 1000)
    assert m["zram"]["orig_mb"] == pytest.approx(1048576000 / 2**20)
    assert m["zram"]["compr_mb"] == pytest.approx(524288000 / 2**20)
    assert m["zram"]["device"] == "zram0"


def test_missing_sources_become_none_not_zero(tmp_path: Path):
    m = fs.system_memory(tmp_path / "nope", tmp_path / "nope2")
    assert m["mem_available_mb"] is None and m["zram"] is None


def test_a_run_is_swapping_when_pages_moved_during_it_or_pressure_was_high():
    quiet = {"pswpin": 100, "pswpout": 1000, "psi_some_avg10": 0.0}
    same = {"pswpin": 100, "pswpout": 1010, "psi_some_avg10": 0.0}
    busy = {"pswpin": 100, "pswpout": 90_000, "psi_some_avg10": 0.0}
    pressed = {"pswpin": 100, "pswpout": 1000, "psi_some_avg10": 6.0}
    assert fs.regime(quiet, same, seconds=60)["swapping"] is False  # 10 pages in 60 s
    assert fs.regime(quiet, busy, seconds=60)["swapping"] is True
    assert fs.regime(quiet, pressed, seconds=60)["swapping"] is True
    r = fs.regime(quiet, busy, seconds=60)
    assert r["pswp_per_s"] == pytest.approx((90_000 - 1000) / 60)
    assert r["psi_some_avg10_max"] == 0.0


def test_regime_is_unknown_without_counters():
    assert fs.regime({"pswpin": None}, {"pswpin": None}, 10)["swapping"] is None


def test_cgroup_base_is_the_app_slice_of_the_users_manager():
    own = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/kitty-1-0.scope\n"
    assert fs.cgroup_parent(own, 1000) == "user.slice/user-1000.slice/user@1000.service/app.slice"
    with pytest.raises(RuntimeError, match=r"user@1000\.service"):
        fs.cgroup_parent("0::/system.slice/x.service\n", 1000)


def test_cgroup_create_and_remove_leave_nothing_behind(tmp_path: Path):
    root = tmp_path / "cg"
    (root / "app.slice").mkdir(parents=True)
    cg = fs.create_cgroup(root, "app.slice", "footprint-1", required=())
    assert cg.is_dir()
    assert fs.remove_cgroup(cg) == "removed"
    assert not cg.exists()
    assert fs.remove_cgroup(cg) == "already-gone"  # idempotent


def test_reclaim_writes_the_amount_and_treats_eagain_as_partial(tmp_path: Path, monkeypatch):
    f = tmp_path / "memory.reclaim"
    f.write_text("")
    assert fs.reclaim(tmp_path, "256M") is True
    assert f.read_text() == "256M"
    real = Path.write_text

    def eagain(self: Path, *a, **k):
        raise OSError(errno.EAGAIN, "not everything could be reclaimed")

    monkeypatch.setattr(Path, "write_text", eagain)
    assert fs.reclaim(tmp_path, "256M") is False  # reclaimed less than asked: not an error
    monkeypatch.setattr(Path, "write_text", real)
    with pytest.raises(FileNotFoundError):
        fs.reclaim(tmp_path / "missing", "1M")


def test_a_cgroup_without_the_reclaim_file_is_refused_at_once_naming_the_missing_feature(
    tmp_path: Path,
):
    root = tmp_path / "cg"
    (root / "app.slice").mkdir(parents=True)
    with pytest.raises(RuntimeError, match=r"memory\.reclaim.*memory controller"):
        fs.create_cgroup(root, "app.slice", "footprint-1")  # a plain directory has no such file
    assert not (root / "app.slice" / "footprint-1").exists()  # and it cleaned up after itself


def test_removal_retries_a_busy_cgroup_a_bounded_number_of_times(monkeypatch: pytest.MonkeyPatch):
    cg = Path("/fake/cg")
    calls = []

    def rmdir(self: Path) -> None:
        calls.append(1)
        if len(calls) < 3:
            raise OSError(errno.EBUSY, "busy")

    monkeypatch.setattr(Path, "rmdir", rmdir)
    sleeps: list[float] = []
    assert fs.remove_cgroup(cg, tries=5, delay=0.5, sleep=sleeps.append) == "removed"
    assert len(calls) == 3 and sleeps == [0.5, 0.5]

    calls.clear()
    monkeypatch.setattr(
        Path, "rmdir", lambda self: (_ for _ in ()).throw(OSError(errno.EBUSY, "x"))
    )
    assert fs.remove_cgroup(cg, tries=3, delay=0.0, sleep=lambda s: None) == "busy"


def test_a_cgroup_with_processes_left_is_killed_through_its_own_kill_file_then_removed(
    tmp_path: Path,
):
    cg = tmp_path / "cg"
    cg.mkdir()
    (cg / "cgroup.kill").write_text("")
    assert fs.kill_cgroup(cg) is True
    assert (cg / "cgroup.kill").read_text() == "1"
    assert fs.kill_cgroup(tmp_path / "missing") is False


def test_swap_traffic_of_our_own_reclaim_can_be_left_out_of_the_regime():
    before = {"pswpin": 0, "pswpout": 0, "psi_some_avg10": 0.0}
    after = {"pswpin": 0, "pswpout": 30_000, "psi_some_avg10": 0.0}  # 120 MB swapped by reclaim
    assert fs.regime(before, after, 100)["swapping"] is True
    r = fs.regime(before, after, 100, exclude_pages=30_000)
    assert r["swapping"] is False and r["excluded_pages"] == 30_000


def test_the_cgroups_own_swap_is_read_in_pages_and_a_missing_file_is_none(tmp_path: Path):
    (tmp_path / "memory.swap.current").write_text(str(4096 * 250) + "\n")
    assert fs.cgroup_swap_pages(tmp_path) == 250
    assert fs.cgroup_swap_pages(tmp_path / "missing") is None


def test_excluded_swap_is_capped_by_what_our_cgroup_actually_lost():
    before = {"pswpin": 0, "pswpout": 1000, "t": 100.0, "cg_swap_pages": 10}
    after = {"pswpin": 5, "pswpout": 31_000, "t": 110.0, "cg_swap_pages": 26_000}
    r = fs.exclusion(before, after)
    assert r == {
        "system_pages": 30_005,
        "cgroup_pages": 25_990,
        "excluded_pages": 25_990,
        "window_s": 10.0,
    }


def test_other_programs_swapping_in_the_window_stay_visible_in_the_flag():
    before = {"pswpin": 0, "pswpout": 0, "t": 0.0, "cg_swap_pages": 0}
    after = {"pswpin": 0, "pswpout": 90_000, "t": 10.0, "cg_swap_pages": 1_000}  # mostly not ours
    r = fs.exclusion(before, after)
    assert r["excluded_pages"] == 1_000


def test_without_cgroup_numbers_nothing_is_excluded():
    before = {"pswpin": 0, "pswpout": 0, "t": 0.0, "cg_swap_pages": None}
    after = {"pswpin": 0, "pswpout": 500, "t": 5.0, "cg_swap_pages": None}
    assert fs.exclusion(before, after)["excluded_pages"] == 0
    assert fs.exclusion(None, after)["excluded_pages"] == 0
