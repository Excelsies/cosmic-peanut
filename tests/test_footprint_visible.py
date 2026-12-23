"""A visible run through the CLI and `Run`: only the compositor (hyprctl) is faked."""

import json
import os
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.test_footprint_hypr import FakeHypr
from tools import footprint as cli
from tools import footprint_hypr as h
from tools import footprint_launch as launch
from tools import footprint_life as life
from tools import footprint_run as fr_run
from tools import footprint_scenarios as scn


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeHypr:
    f = FakeHypr()
    monkeypatch.setattr(h, "_hyprctl", f)
    monkeypatch.setattr(cli, "PERF", tmp_path)
    monkeypatch.setattr(fr_run, "PERF", tmp_path)
    monkeypatch.setattr(launch, "sink_inputs", lambda: 0)  # pactl: the sound server's own tool
    return f


linux_only = pytest.mark.skipif(sys.platform != "linux", reason="runs the harness (/proc)")
VISIBLE = ["run", "switch", "--allow-visible", "--monitor", "DP-1"]


def test_cli_refuses_an_occupied_workspace_without_launching(
    fake: FakeHypr, capsys: pytest.CaptureFixture[str]
):
    fake.add(77, "4")
    assert cli.main(VISIBLE) == 2
    assert "DP-1" in capsys.readouterr().err
    assert fake.log == []


def test_cli_size_is_for_visible_runs_only(fake: FakeHypr):
    with pytest.raises(SystemExit, match="--size"):
        cli.main(["run", "hidden-capture", "--size", "full"])
    assert fake.log == []


def test_cli_refuses_a_bad_size(fake: FakeHypr, capsys: pytest.CaptureFixture[str]):
    assert cli.main([*VISIBLE, "--size", "huge"]) == 2
    assert "size" in capsys.readouterr().err


def on_dispatch(monkeypatch: pytest.MonkeyPatch, fake: FakeHypr, then: Callable[[str], None]):
    """Call `then(command)` when the compositor is asked to start the app."""

    def hyprctl(*args: str) -> str:
        out = fake(*args)
        if args[0] == "dispatch":
            then(args[1])
        return out

    monkeypatch.setattr(h, "_hyprctl", hyprctl)


@linux_only
def test_a_foreign_window_during_the_launch_aborts_the_run_and_says_why(
    fake: FakeHypr, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    on_dispatch(monkeypatch, fake, lambda _cmd: fake.add(77, "4", cls="intruder"))
    assert cli.main([*VISIBLE, "--size", "full"]) == 1
    art = json.loads(next(tmp_path.glob("switch-*.json")).read_text())
    assert "intruder" in art["error"] and "summary" not in art
    assert art["placement"] == "visible" and art["config"]["window_size"] == [2560, 1440]
    assert 'workspace="4 silent"' in fake.log[0] and 'size="2560 1440"' in fake.log[0]
    assert len(fake.log) == 1  # nothing was switched or restored


def dump(requests: list[str], *, ready: bool = True, draws: bool = True) -> dict:
    ev = [[1000 + 100 * i, "switch_request", label] for i, label in enumerate(requests)]
    frames = {
        str(i): {
            "path": "/p",
            "ev": [[t + 10, "doc_start", None]] + ([[t + 40, "port_ready", None]] if ready else []),
            "draws": [t + 40, t + 73] if draws else [],
        }
        for i, (t, _n, _l) in enumerate(ev)
    }
    return {"now": 20_000, "raf": [], "ev": ev, "frames": frames}


class StandInApp:
    """What the harness sees of a started app: `ports.json`, a marked process, the control socket."""

    def __init__(
        self,
        run_dir: Path,
        probe: dict | None = None,
        on: Callable[[str], None] = lambda _cmd: None,
        socket: bool = True,
    ) -> None:
        self.process = subprocess.Popen(
            ["sleep", "60"], env={"FOOTPRINT_RUN_DIR": str(run_dir)}, start_new_session=True
        )
        process = self.process
        results: dict[str, object] = {
            "marks": {"loaded": 1.0},
            "host_stats": {
                "requests": [[1.0, "/", 200, 1]],
                "settings_saves": [[1.0, 0.001]],
                "clicks": [],
            },
            "modules": {},
            "tracemalloc": {"total_mb": 1},
        }

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                req = json.loads(self.rfile.readline())
                cmd = req["cmd"]
                result = results.get(cmd, "1")
                if cmd == "js" and "dump()" in req["code"]:
                    cmd, result = "dump", json.dumps(probe)
                on(cmd)
                if cmd == "quit":
                    process.kill()
                    process.wait()
                self.wfile.write((json.dumps({"ok": True, "result": result}) + "\n").encode())

        self.server = None
        if socket:
            path = str(run_dir / "ctl/ctl.sock")
            self.server = socketserver.ThreadingUnixStreamServer(path, Handler)
            threading.Thread(target=self.server.serve_forever, daemon=True).start()
        (run_dir / "ctl/ports.json").write_text(json.dumps({"pid": process.pid}))

    def close(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        self.process.kill()
        self.process.wait()


SWITCH = scn.Scenario(
    "sw", "one switch", 1.0, 0.0, needs_visible=True, probe=True,
    plan=lambda: [(0.2, "next", "A->B")],
)  # fmt: skip


class Harness:
    """Run SWITCH visibly against a StandInApp started by the compositor's dispatch."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, fake: FakeHypr, short: str) -> None:
        self.fake, self.short = fake, Path(short)
        self.apps: list[StandInApp] = []
        self.commands: list[str] = []
        self.monkeypatch = monkeypatch
        monkeypatch.setattr(fr_run, "PERF", self.short)

    def run(self, tracemalloc: bool = False, **app: object) -> tuple[dict, bool]:
        def start(command: str) -> None:
            self.commands.append(command)
            run_dir = next((self.short / "work").iterdir())
            self.apps.append(StandInApp(run_dir, **app))  # type: ignore[arg-type]

        on_dispatch(self.monkeypatch, self.fake, start)
        opt = fr_run.Options(spot=h.visible_spot("DP-1"), interval=0.2, tracemalloc=tracemalloc)
        path, ok = fr_run.Run(SWITCH, opt).execute()
        return json.loads(path.read_text()), ok


@pytest.fixture
def stand_in(monkeypatch: pytest.MonkeyPatch, fake: FakeHypr) -> Iterator[Harness]:
    with tempfile.TemporaryDirectory(dir="/tmp") as short:  # AF_UNIX paths are short
        harness = Harness(monkeypatch, fake, short)
        try:
            yield harness
        finally:
            for app in harness.apps:
                app.close()


@linux_only
def test_a_run_whose_transitions_match_the_plan_has_a_summary(stand_in: Harness):
    art, ok = stand_in.run(probe=dump(["A->B"]))
    assert ok and art["error"] is None and art["summary"]
    assert [t["label"] for t in art["transitions"]] == ["A->B"]


@linux_only
@pytest.mark.parametrize(
    ("probe", "word"),
    [
        (dump([]), "planned"),
        (dump(["B->C"]), "planned"),
        (dump(["A->B"], ready=False), "ready"),
        (dump(["A->B"], draws=False), "drew"),
    ],
    ids=["no-request", "other-switch", "never-ready", "never-drew"],
)
def test_missing_switch_data_fails_the_run_instead_of_reading_as_clean(
    stand_in: Harness, probe: dict, word: str
):
    art, ok = stand_in.run(probe=probe)
    assert not ok and word in art["error"] and "summary" not in art
    assert art["probe_data"]  # what was measured is kept


@linux_only
def test_tracemalloc_keeps_the_probe_dump(stand_in: Harness):
    art, ok = stand_in.run(probe=dump(["A->B"]), tracemalloc=True)
    assert ok
    assert art["probe_data"]["ev"] and art["probe_data"]["tracemalloc"] == {"total_mb": 1}


@linux_only
@pytest.mark.parametrize("during", ["dump", "modules"])
def test_a_foreign_window_while_measuring_or_collecting_aborts_the_run(
    stand_in: Harness, fake: FakeHypr, during: str
):
    def intrude(cmd: str) -> None:
        if cmd == during:
            fake.add(77, "4", cls="intruder")

    art, ok = stand_in.run(probe=dump(["A->B"]), on=intrude)
    assert not ok and "intruder" in art["error"] and art["leftover_pids"] == []


@linux_only
def test_a_foreign_window_while_waiting_for_the_control_socket_aborts_at_once(
    stand_in: Harness, fake: FakeHypr
):
    timer = threading.Timer(0.5, lambda: fake.add(77, "4", cls="intruder"))
    timer.start()
    t0 = time.monotonic()
    art, ok = stand_in.run(socket=False)
    timer.join()
    assert not ok and "intruder" in art["error"] and time.monotonic() - t0 < 8
    assert stand_in.apps[0].process.poll() is not None and art["leftover_pids"] == []


@linux_only
def test_an_app_that_shows_up_after_the_launch_was_aborted_does_not_survive(
    fake: FakeHypr, monkeypatch: pytest.MonkeyPatch
):
    late: list[subprocess.Popen[bytes]] = []
    timers: list[threading.Timer] = []
    with tempfile.TemporaryDirectory(dir="/tmp") as short:
        monkeypatch.setattr(fr_run, "PERF", Path(short))

        def start(_command: str) -> None:
            env = {"FOOTPRINT_RUN_DIR": str(next(Path(short, "work").iterdir()))}
            fake.add(77, "4", cls="intruder")
            timers.append(
                threading.Timer(
                    1.0, lambda: late.append(subprocess.Popen(["sleep", "60"], env=env))
                )
            )
            timers[0].start()

        on_dispatch(monkeypatch, fake, start)
        fr_run.Run(SWITCH, fr_run.Options(spot=h.visible_spot("DP-1"))).execute()
    timers[0].join()
    try:
        assert late[0].wait(2) == -signal.SIGTERM
    finally:
        late[0].kill()
        late[0].wait()


@linux_only
def test_the_app_is_told_which_harness_it_belongs_to_and_how_long_it_may_live(stand_in: Harness):
    stand_in.run(probe=dump(["A->B"]))
    me = os.getpid()
    assert f"--harness {me} {life.start_time(me)}" in stand_in.commands[0]
    assert "--max-seconds" in stand_in.commands[0]


@linux_only
def test_a_signal_during_cleanup_lets_cleanup_finish_and_is_raised_afterwards(stand_in: Harness):
    def interrupt(cmd: str) -> None:
        if cmd == "quit":
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.3)

    with life.interrupts_raise(), pytest.raises(life.Interrupted, match="SIGTERM"):
        stand_in.run(probe=dump(["A->B"]), on=interrupt)
    assert stand_in.apps[0].process.poll() is not None
    art = json.loads(next(stand_in.short.glob("sw-*.json")).read_text())
    assert art["leftover_pids"] == []


@linux_only
def test_the_workspace_is_checked_again_right_before_the_launch(fake: FakeHypr):
    spot = h.visible_spot("DP-1")
    fake.add(77, "4", cls="intruder")
    path, ok = fr_run.Run(scn.scenarios()["switch"], fr_run.Options(spot=spot)).execute()
    assert not ok and "intruder" in json.loads(path.read_text())["error"]
    assert fake.log == []
