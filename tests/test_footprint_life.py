"""tools.footprint_life: the run lock, interrupt handling and the stop ladder (real processes)."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tools import footprint_life as fl

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")


def alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(") ")[1][0] not in "ZX"
    except OSError:
        return False


def test_a_second_lock_on_the_same_file_is_refused_with_a_clear_message(tmp_path: Path):
    with (
        fl.RunLock(tmp_path / ".lock"),
        pytest.raises(fl.LockHeld, match="another footprint run"),
        fl.RunLock(tmp_path / ".lock"),
    ):
        pass
    with fl.RunLock(tmp_path / ".lock"):  # released on exit
        pass


def test_a_refused_second_run_does_not_blank_the_holders_pid(tmp_path: Path):
    lock = tmp_path / ".lock"
    with fl.RunLock(lock):
        holder = lock.read_text()
        assert holder == str(os.getpid())
        with pytest.raises(fl.LockHeld), fl.RunLock(lock):
            pass
        assert lock.read_text() == holder


def test_sigterm_and_sighup_become_an_exception_so_finally_blocks_run():
    before = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP))
    with fl.interrupts_raise():
        with pytest.raises(fl.Interrupted):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)
        with pytest.raises(fl.Interrupted):
            os.kill(os.getpid(), signal.SIGHUP)
            time.sleep(1)
    assert (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)) == before


MARK = ("FOOTPRINT_RUN_DIR", "/tmp/footprint-test-run")


def spawn_marked(*cmd: str, value: str = MARK[1]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(list(cmd), env={**os.environ, MARK[0]: value})


def start_of(pid: int) -> int:
    return fl.start_time(pid)


def spawn_orphaning_tree() -> tuple[int, int]:
    """A root that exits at once, leaving a child (so descendants(root) would be empty)."""
    code = (
        "import subprocess,sys,time;"
        "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
        "print(c.pid,flush=True)"
    )
    p = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, MARK[0]: MARK[1]},
    )
    child = int((p.stdout.readline() if p.stdout else "0").strip())
    p.wait()
    return p.pid, child


@linux_only
def test_stop_tree_kills_marked_children_that_outlive_their_root():
    root, child = spawn_orphaning_tree()
    assert alive(child)
    left = fl.stop_tree(root, {}, ctl=None, waits=(0.2, 1.0, 1.0), env_marker=MARK)
    assert left == []
    assert not alive(child)


@linux_only
def test_a_process_with_the_run_dir_only_on_its_command_line_is_not_ours_and_survives():
    innocent = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(60)", MARK[1] + "/app.log"]
    )  # like `tail -f <run>/app.log`
    try:
        assert innocent.pid not in fl.pids_with_env(*MARK)
        left = fl.stop_tree(0, {}, ctl=None, waits=(0.1, 0.1, 0.1), env_marker=MARK)
        assert left == []
        assert alive(innocent.pid)  # never signalled
    finally:
        innocent.kill()
        innocent.wait()


@linux_only
def test_a_process_started_with_the_variable_is_found_by_exact_key_value():
    ours = spawn_marked("sleep", "60")
    other = spawn_marked("sleep", "60", value=MARK[1] + "-2")  # same prefix, different value
    try:
        found = fl.pids_with_env(*MARK)
        assert ours.pid in found and other.pid not in found
        assert os.getpid() not in found
    finally:
        for p in (ours, other):
            p.kill()
            p.wait()


@linux_only
def test_a_reused_pid_with_a_different_start_time_is_not_signalled():
    p = subprocess.Popen(["sleep", "60"])  # not marked, not our tree
    try:
        stale = {p.pid: fl.start_time(p.pid) + 12345}  # the pid we "saw" was a different process
        left = fl.stop_tree(0, stale, ctl=None, waits=(0.1, 0.1, 0.1))
        assert left == []
        assert alive(p.pid)
        genuine = {p.pid: fl.start_time(p.pid)}
        left = fl.stop_tree(0, genuine, ctl=None, waits=(0.2, 1.0, 1.0))
        assert left == [] and not alive(p.pid)
    finally:
        p.kill()
        p.wait()


@linux_only
def test_stop_tree_reports_what_it_could_not_stop(monkeypatch: pytest.MonkeyPatch):
    p = subprocess.Popen(["sleep", "60"])
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)  # nothing can be killed
    left = fl.stop_tree(p.pid, {p.pid: fl.start_time(p.pid)}, ctl=None, waits=(0.1, 0.1, 0.1))
    monkeypatch.undo()
    p.kill()
    p.wait()
    assert left == [p.pid]
