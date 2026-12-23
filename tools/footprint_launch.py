"""Launch and control helpers for tools.footprint: the control socket, the app command line, the
isolated environment, scripted UI actions, GPU sampling and machine facts."""

import json
import shlex
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tools import footprint_proc as fp
from tools.footprint_scenarios import REPO


class Ctl:
    def __init__(self, path: Path) -> None:
        self.path = path

    def call(self, **req: Any) -> Any:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(60)
            s.connect(str(self.path))
            s.sendall((json.dumps(req) + "\n").encode())
            line = s.makefile().readline()
        out = json.loads(line)
        if not out["ok"]:
            raise RuntimeError(out["error"])
        return out["result"]


def git_state() -> dict[str, Any]:
    def run(*a: str) -> str:
        return subprocess.run(["git", *a], cwd=REPO, capture_output=True, text=True).stdout.strip()

    return {"commit": run("rev-parse", "HEAD"), "dirty": bool(run("status", "--porcelain"))}


def sink_inputs() -> int:
    r = subprocess.run(["pactl", "list", "short", "sink-inputs"], capture_output=True, text=True)
    return len(r.stdout.splitlines())


def gpu_sampler(
    stop: threading.Event, out: list[dict[str, Any]], errors: list[str], t0: float, every: float
) -> None:
    while not stop.is_set():
        try:
            txt = subprocess.run(
                ["nvidia-smi", "pmon", "-c", "1", "-s", "m"],
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout
            out.append({"t": time.monotonic() - t0, "mb": fp.parse_pmon(txt)})
        except (OSError, subprocess.SubprocessError) as e:
            errors.append(f"{type(e).__name__}: {e}")
            return
        stop.wait(every)


def build_command(
    run_dir: Path, args: list[str], env: dict[str, str], probe: bool, launcher: list[str]
) -> str:
    app = [sys.executable, "-m", "tools.footprint_app", "--ctl", str(run_dir / "ctl"), *launcher]
    if probe:
        app += ["--probe", str(REPO / "tools" / "footprint_probe.js")]
    app += ["--", "--home", str(run_dir / "home"), *args]
    envs = [f"{k}={v}" for k, v in env.items()]
    inner = f"exec env -C {shlex.quote(str(REPO))} {shlex.join(envs)} {shlex.join(app)}"
    return f"sh -c {shlex.quote(inner + f' >{shlex.quote(str(run_dir / "app.log"))} 2>&1')}"


def wait_for(pred: Callable[[], Any], timeout: float, what: str) -> Any:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.1)
    raise TimeoutError(f"timed out after {timeout:.0f} s waiting for {what}")


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):  # not there yet, or half written
        return None


def run_action(ctl: Ctl, kind: str, arg: Any) -> None:
    if kind == "select":
        code = (
            "(()=>{const c=[...document.querySelectorAll('.card')].find(c=>"
            f"c.querySelector('.card-name')?.textContent==={json.dumps(arg)});"
            "if(!c)return 'missing';window.__fp&&window.__fp.mark('select',"
            f"{json.dumps(arg)});c.querySelector('.card-main').click();return 'ok'}})()"
        )
        if ctl.call(cmd="js", code=code) != "ok":
            raise RuntimeError(f"no library card named {arg!r}")
    elif kind == "open":
        ctl.call(cmd="key", key="l")
    elif kind == "close":
        ctl.call(cmd="key", key="Escape")
    elif kind == "next":
        ctl.call(
            cmd="js", code=f"window.__fp&&window.__fp.mark('switch_request',{json.dumps(arg)})"
        )
        ctl.call(cmd="key", key="n")
    elif kind == "key":
        ctl.call(cmd="key", key=arg)
    elif kind == "js":
        ctl.call(cmd="js", code=arg)
    elif kind not in ("segment", "zeroscan", "reclaim"):
        raise ValueError(kind)


RUN_DIR_VAR = "FOOTPRINT_RUN_DIR"  # marks every process the launch starts (see footprint_life)


def isolated_env(run_dir: Path, cache: Path, extra: dict[str, str]) -> dict[str, str]:
    """Everything the app and WebKit would write goes under the run's own directories."""
    env = {
        "TIDALVIZ_PLAYER_SINK": "fakesink",
        "XDG_CACHE_HOME": str(cache),
        RUN_DIR_VAR: str(run_dir),
    }
    for var, sub in (
        ("XDG_DATA_HOME", "data"),
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_STATE_HOME", "state"),
    ):
        (run_dir / "xdg" / sub).mkdir(parents=True, exist_ok=True)
        env[var] = str(run_dir / "xdg" / sub)
    return {**env, **extra}


def prepare_cache(cache: Path) -> None:
    (cache / "gstreamer-1.0").mkdir(parents=True, exist_ok=True)
    real = Path.home() / ".cache" / "gstreamer-1.0"
    if real.is_dir() and not any((cache / "gstreamer-1.0").iterdir()):
        for f in real.iterdir():  # read-only use of the owner's registry: a copy, so no rescan
            (cache / "gstreamer-1.0" / f.name).write_bytes(f.read_bytes())
