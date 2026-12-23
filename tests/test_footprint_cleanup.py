"""Stopping an app that has no control socket yet, and an app outliving its harness.

Real child processes, marked as a run's processes are; the app itself is never started.
"""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tools import footprint_life as fl

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")

REPO = Path(__file__).resolve().parent.parent
# per process: a concurrent pytest session must not stop this one's children, nor it theirs
MARK = ("FOOTPRINT_RUN_DIR", f"/tmp/footprint-test-cleanup-{os.getpid()}")


def marked(code: str = "import time; time.sleep(60)") -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", code], env={**os.environ, MARK[0]: MARK[1]}, cwd=REPO
    )


class DeadSocket:
    def call(self, **_req: object) -> None:
        raise OSError("no socket yet")


@pytest.mark.parametrize("ctl", [None, DeadSocket()], ids=["no-control", "quit-fails"])
def test_an_app_that_cannot_be_asked_to_quit_is_signalled_at_once(ctl: object):
    p = marked()
    t0 = time.monotonic()
    try:
        assert fl.stop_tree(0, {}, ctl, env_marker=MARK) == []  # the real 20/15/5 s ladder
        assert time.monotonic() - t0 < 3
        assert p.wait(1) == -15
    finally:
        p.kill()
        p.wait()


def test_an_app_that_appears_after_the_launch_was_aborted_is_stopped_too():
    late: list[subprocess.Popen[bytes]] = []
    timer = threading.Timer(1.0, lambda: late.append(marked()))
    timer.start()
    try:
        assert fl.stop_tree(0, {}, None, env_marker=MARK, appear_within=3.0) == []
        assert late and late[0].wait(1) == -15
    finally:
        timer.join()
        for p in late:
            p.kill()
            p.wait()


def test_an_app_that_ignores_sigterm_is_killed():
    p = marked(
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('up', flush=True)\n"
        "time.sleep(60)"
    )
    time.sleep(0.5)
    try:
        assert fl.stop_tree(0, {}, None, waits=(20.0, 0.5, 2.0), env_marker=MARK) == []
        assert p.wait(1) == -9
    finally:
        p.kill()
        p.wait()


# the app side: a watchdog thread, so it works while the main (GTK) thread is stuck
APP = """
import sys, time
from tools import footprint_life as fl
def hung_close():
    time.sleep(600)
fl.watch_harness(int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3]), hung_close,
                 interval=0.1, grace=0.3)
time.sleep(600)
"""


def app(harness: int, start: int, max_seconds: float) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", APP, str(harness), str(start), str(max_seconds)], cwd=REPO
    )


@pytest.fixture
def harness() -> "object":
    p = subprocess.Popen(["sleep", "60"])
    yield p
    p.kill()
    p.wait()


def test_an_app_whose_harness_dies_exits_although_its_main_thread_is_stuck(harness):
    a = app(harness.pid, fl.start_time(harness.pid), 600)
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            a.wait(1.0)  # the harness is alive
        harness.kill()  # not reaped yet: a zombie must count as gone
        assert a.wait(5) == fl.EXIT_ORPHANED
    finally:
        a.kill()
        a.wait()


def test_a_reused_harness_pid_counts_as_gone(harness):
    a = app(harness.pid, fl.start_time(harness.pid) + 1, 600)
    try:
        assert a.wait(5) == fl.EXIT_ORPHANED
    finally:
        a.kill()
        a.wait()


def test_the_app_never_outlives_its_maximum_lifetime(harness):
    a = app(harness.pid, fl.start_time(harness.pid), 0.5)
    try:
        assert a.wait(5) == fl.EXIT_ORPHANED
    finally:
        a.kill()
        a.wait()


def test_the_processes_below_an_orphaned_app_go_with_it(harness, tmp_path: Path):
    code = (
        "import subprocess, sys\n"
        "c = subprocess.Popen(['sleep', '60'])\n"
        "open(sys.argv[4], 'w').write(str(c.pid))\n" + APP
    )
    pid_file = tmp_path / "child"
    args = [str(harness.pid), str(fl.start_time(harness.pid)), "0.5", str(pid_file)]
    a = subprocess.Popen([sys.executable, "-c", code, *args], cwd=REPO)
    try:
        assert a.wait(5) == fl.EXIT_ORPHANED
        time.sleep(0.2)
        assert not fl.is_alive(int(pid_file.read_text()))
    finally:
        a.kill()
        a.wait()


# the launcher: only the product's app and the patching of it are stood in for
LAUNCHER = """
import sys, time, types
sys.modules["tidalviz.app"] = types.SimpleNamespace(main=lambda _argv: time.sleep(600))
from tools import footprint_app as fa
fa.install_patches = lambda *a: None
fa.main(["--ctl", sys.argv[1], "--harness", sys.argv[2], sys.argv[3], "--max-seconds", "600"])
"""


def test_the_launcher_ties_the_app_to_the_harness_it_was_given(harness, tmp_path: Path):
    cmd = [sys.executable, "-c", LAUNCHER, str(tmp_path)]
    a = subprocess.Popen([*cmd, str(harness.pid), str(fl.start_time(harness.pid))], cwd=REPO)
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            a.wait(2.0)
        harness.kill()
        assert a.wait(10) == fl.EXIT_ORPHANED
    finally:
        a.kill()
        a.wait()
