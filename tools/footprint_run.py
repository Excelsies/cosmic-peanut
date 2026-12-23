"""One scenario run: start the app, drive the sampling loop, stop everything, write the artifact.

`Run.execute()` never leaves the app (or its cgroup) behind. A visible run is checked before the
window is started and on every tick, and aborted once its monitor is no longer ours to use
(footprint_hypr.spot_problem). A run that fails, is partial (its plan did not fully execute), leaves
processes or its cgroup behind, or disturbs our window's placement is written with the reason and
**no summary**.
"""

import dataclasses
import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from tools import footprint_hypr as hypr
from tools import footprint_launch as launch
from tools import footprint_life as life
from tools import footprint_loop as floop
from tools import footprint_proc as fp
from tools import footprint_report as fr
from tools import footprint_sampler as fsam
from tools import footprint_scenarios as scn
from tools import footprint_summaries as fsum
from tools import footprint_switch as fsw
from tools import footprint_sys as fsys
from tools import footprint_zero as fz

PERF = scn.PERF
SCHEMA = fr.SCHEMA
SEED_SETTINGS = {"photosensitivityNoticeSeen": True}
LAUNCH_GRACE_S = 5.0  # after an aborted launch, how long the app may still take to appear
LIFETIME_SLACK_S = 300.0  # the app's maximum lifetime beyond the sampled time (load, collect)
PROBE_LIMITS = [
    "rAF stamps of an iframe removed before its 500 ms flush are lost for the last <= 500 ms "
    "(a best-effort flush runs on pagehide)",
    "rAF gaps and draw-call stamps are main-thread times, not presented-frame times",
    "if that flush fails, the old plugin's last <= 500 ms read as missed frames",
]
REGIME_NOTE = (
    "swap traffic of our own cgroup reclaim is left out of the swapping flag: the system-wide page "
    "counters between the reclaim and 10 s after it (or the end of the run), capped by the growth "
    "of the cgroup's own memory.swap.current, so other programs swapping stay visible"
)


@dataclasses.dataclass
class Options:
    label: str = ""
    seconds: float | None = None
    env: dict[str, str] = dataclasses.field(default_factory=dict)
    app_args: list[str] = dataclasses.field(default_factory=list)
    launcher_args: list[str] = dataclasses.field(default_factory=list)
    probe: bool | None = None
    tracemalloc: bool = False
    blank_page: str | None = None
    spot: hypr.Spot | None = None  # where a visible run goes; None is hidden
    skip_actions: set[str] = dataclasses.field(default_factory=set)
    interval: float = 1.0
    cache: Path | None = None


class Run:
    def __init__(self, sc: scn.Scenario, opt: Options) -> None:
        self.sc, self.opt = sc, opt
        self.stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.run_dir = PERF / "work" / f"{sc.name}-{self.stamp}"
        self.probe = sc.probe if opt.probe is None else opt.probe
        self.total = opt.seconds if opt.seconds is not None else sc.seconds
        self.plan = scn.without_kinds(sc.plan() if sc.plan else [], opt.skip_actions)
        self.ws = opt.spot.target if opt.spot else hypr.HIDDEN_WORKSPACE
        self.ws_name = opt.spot.workspace if opt.spot else hypr.HIDDEN_WORKSPACE
        self.size = opt.spot.size if opt.spot else hypr.DEFAULT_SIZE
        self.sampler: fsam.TreeSampler | None = None
        self.ctl: launch.Ctl | None = None
        self.pid = 0
        self.launched = False  # the compositor was asked to start the app
        self.cgroup: Path | None = None
        self.err: str | None = None
        self.interrupted: BaseException | None = None
        self.classes: list[dict[str, Any]] = []
        self.threads: list[dict[str, Any]] = []
        self.gpu: list[dict[str, Any]] = []
        self.gpu_errors: list[str] = []
        self.placement_problems: list[str] = []
        self.drive: floop.DriveResult | None = None
        self.monitor: hypr.MonitorInfo | None = None
        self.marks: dict[str, float] = {}
        self.probe_dump: Any = None
        self.host_stats: Any = None
        self.inspected: Any = None
        self.transitions: list[dict[str, Any]] = []
        self.vm: dict[str, Any] = {}  # swap counters around our own reclaim
        self.cgroup_removed: bool | None = None

    # ---- steps -------------------------------------------------------------------------------

    def _prepare(self) -> tuple[list[str], dict[str, str], list[str]]:
        sc, opt = self.sc, self.opt
        for d in ("home", "ctl"):
            (self.run_dir / d).mkdir(parents=True)
        (self.run_dir / "home" / "settings.json").write_text(
            json.dumps({**SEED_SETTINGS, **sc.seed})
        )
        cache = opt.cache or PERF / "cache"
        launch.prepare_cache(cache)
        args = list(opt.app_args) + (["--source", sc.source] if sc.source else [])
        args += [str(p) for p in sc.files()] if sc.files else []
        environ = launch.isolated_env(self.run_dir, cache, opt.env)
        launcher = (
            (["--tracemalloc"] if opt.tracemalloc else [])
            + (["--shell-url", opt.blank_page] if opt.blank_page else [])
            + opt.launcher_args
        )
        return args, environ, launcher

    def _start(self, args: list[str], environ: dict[str, str], launcher: list[str]) -> None:
        if self.sc.cgroup:  # a private cgroup (no unit): only our processes are reclaimed from it
            parent = fsys.cgroup_parent(Path("/proc/self/cgroup").read_text(), os.getuid())
            self.cgroup = fsys.create_cgroup(
                Path("/sys/fs/cgroup"), parent, f"footprint-{self.stamp}"
            )
            launcher = [
                *launcher,
                "--cgroup",
                str(self.cgroup),
                "--allow-ptrace",
            ]  # ptrace: zero scan
        me = os.getpid()
        launcher = [
            *launcher,
            "--harness",
            str(me),
            str(life.start_time(me)),
            "--max-seconds",
            str(self.total + LIFETIME_SLACK_S),
        ]
        cmd = launch.build_command(self.run_dir, args, environ, self.probe, launcher)
        self._check_spot()  # the last look before a window appears
        self.launched = True
        hypr.exec_on_workspace(cmd, self.ws, size=self.size)
        ports = self.run_dir / "ctl" / "ports.json"

        def started() -> Any:
            self._check_spot()
            return launch.read_json(ports)

        self.pid = int(launch.wait_for(started, 60, "host start")["pid"])
        self.sampler = fsam.TreeSampler(self.pid)
        self.ctl = launch.Ctl(self.run_dir / "ctl" / "ctl.sock")

        def listening() -> bool:
            self._check_spot()
            return (self.run_dir / "ctl" / "ctl.sock").exists()

        launch.wait_for(listening, 30, "control socket")

    def _check_spot(self) -> None:
        """Abort a visible run once its monitor is no longer ours to use."""
        if self.opt.spot is None:
            return
        marker = str(self.run_dir)
        problem = hypr.spot_problem(
            self.opt.spot, lambda pid: life.has_env(pid, launch.RUN_DIR_VAR, marker)
        )
        if problem:
            raise RuntimeError(f"visible run aborted: {problem}")

    def _do_action(self, kind: str, arg: Any) -> dict[str, Any]:
        """Run one planned action; extra fields for its event."""
        assert self.sampler is not None and self.ctl is not None
        if kind == "zeroscan":
            t = time.monotonic()
            roles = {
                p: s.role
                for p, s in (self.sampler.samples[-1].procs.items() if self.sampler.samples else [])
            }
            scan = fz.scan_tree(
                roles, self.sampler.seen, start_of=life.start_time, readable={self.pid}
            )
            return {"zero": scan, "scan_delayed_tick_s": time.monotonic() - t}
        if kind == "reclaim":
            if self.cgroup is None:
                raise RuntimeError("reclaim needs a scenario with its own cgroup")
            self.vm["before"] = self._vm_snapshot()
            full = fsys.reclaim(self.cgroup, arg)
            self.vm["reclaimed_at"] = time.monotonic()
            return {"fully_reclaimed": full}
        launch.run_action(self.ctl, kind, arg)
        return {}

    def _on_tick(self, snap_state: dict[str, float]):
        pid = self.pid

        def tick(now: float) -> None:
            assert self.sampler is not None
            self._check_spot()
            if now >= snap_state["classes"]:
                snap_state["classes"] = now + (5.0 if now < 20 else 30.0)
                self._snapshot_classes(now)
            if now >= snap_state["threads"]:
                snap_state["threads"] = now + 10.0
                self.threads.append({"t": now, "ticks": fp.thread_ticks(pid)})
            if now >= snap_state["place"]:
                snap_state["place"] = now + 10.0
                problem = hypr.placement_problem(pid, self.ws_name)
                if problem:
                    self.placement_problems.append(f"t={now:.0f}s: {problem}")
            at = self.vm.get("reclaimed_at")
            if at is not None and "after" not in self.vm and time.monotonic() - at >= 10.0:
                self.vm["after"] = self._vm_snapshot()

        return tick

    def _vm_snapshot(self) -> dict[str, Any]:
        """System swap counters plus our cgroup's own swap, for the reclaim exclusion."""
        snap = fsys.system_memory()
        snap["t"] = time.monotonic()
        snap["cg_swap_pages"] = fsys.cgroup_swap_pages(self.cgroup) if self.cgroup else None
        return snap

    def _snapshot_classes(self, at: float) -> None:
        assert self.sampler is not None
        for p in self.sampler.tree:
            s = self.sampler.samples[-1].procs.get(p) if self.sampler.samples else None
            c = fp.read_classes(p) if s else None
            if s and c is not None:
                self.classes.append({"t": at, "pid": p, "role": s.role, "classes": c})

    def _measure(self) -> None:
        assert self.sampler is not None and self.ctl is not None
        ctl, state = self.ctl, {"classes": 0.0, "threads": 0.0, "place": 0.0}
        t0 = time.monotonic()

        def marks() -> dict[str, float]:
            self.marks = ctl.call(cmd="marks")
            return self.marks

        def loaded(_t: float) -> None:
            self.monitor = hypr.monitor_of_pid(self.pid)

        try:
            self.drive = floop.drive(
                sampler=self.sampler,
                marks=marks,
                do_action=self._do_action,
                plan=self.plan,
                total=self.total,
                interval=self.opt.interval,
                clock=time.monotonic,
                sleep=time.sleep,
                on_tick=self._on_tick(state),
                on_loaded=loaded,
            )
        finally:
            self.t_loop = time.monotonic() - t0
        end = self.drive.end
        self.threads.append({"t": end, "ticks": fp.thread_ticks(self.pid)})  # before the probe dump
        self._snapshot_classes(end)

    def _collect(self) -> None:
        assert self.ctl is not None and self.drive is not None
        ctl = self.ctl

        def ask(**req: Any) -> Any:
            out = ctl.call(**req)
            self._check_spot()  # a visible run is disturbed until its last answer
            return out

        self.marks = ask(cmd="marks")
        self.host_stats = ask(cmd="host_stats")
        ran_select = any(e["label"] in ("select", "next") for e in self.drive.events)
        if not self.opt.blank_page:
            missing = fsw.unfired(self.host_stats, ran_select)
            if missing:
                raise RuntimeError(f"host wrappers never fired: {missing} (renamed call site?)")
        if self.probe:
            self.probe_dump = json.loads(ask(cmd="js", code="JSON.stringify(window.__fp.dump())"))
            self.transitions = fsw.analyze(self.probe_dump)
            for i, tr in enumerate(self.transitions):
                nxt = (
                    self.transitions[i + 1]["request_epoch_ms"]
                    if i + 1 < len(self.transitions)
                    else float("inf")
                )
                tr["host"] = fsw.host_counts(self.host_stats, tr["request_epoch_ms"], nxt)
        self.inspected = ask(cmd="modules")
        if self.opt.tracemalloc:
            self.probe_dump = {**(self.probe_dump or {}), "tracemalloc": ask(cmd="tracemalloc")}
        if self.probe and self.opt.spot:  # hidden plugins render nothing, so never become ready
            planned = [str(arg) for _t, kind, arg in self.plan if kind == "next"]
            problems = fsw.switch_problems(self.transitions, planned) if planned else []
            if problems:
                raise RuntimeError(f"switch data incomplete: {'; '.join(problems)}")

    def _stop(self) -> list[int]:
        seen = self.sampler.seen if self.sampler else {}
        leftover = life.stop_tree(
            self.pid,
            seen,
            self.ctl,
            env_marker=(launch.RUN_DIR_VAR, str(self.run_dir)),
            appear_within=LAUNCH_GRACE_S if self.launched and not self.pid else 0.0,
        )
        if self.cgroup is not None:
            if leftover:  # only processes of the cgroup we created can be affected
                fsys.kill_cgroup(self.cgroup)
                time.sleep(0.5)
                leftover = [p for p in leftover if life.is_alive(p)]
            state = fsys.remove_cgroup(self.cgroup)
            self.cgroup_removed = state in ("removed", "already-gone")
            if not self.cgroup_removed:
                self.err = (
                    self.err + "; " if self.err else ""
                ) + f"cgroup {self.cgroup.name} not removed"
        return leftover

    # ---- the whole run -----------------------------------------------------------------------

    def execute(self) -> tuple[Path, bool]:
        sc, opt = self.sc, self.opt
        args, environ, launcher = self._prepare()
        load = os.getloadavg()
        mem_before = fsys.system_memory()
        before = {"sink_inputs": launch.sink_inputs(), "loadavg": load}
        if load[0] > 0.25 * (os.cpu_count() or 1):
            print(
                f"WARNING: load average {load[0]:.1f}: CPU and timing figures are not a baseline",
                file=sys.stderr,
            )
        t_launch_wall, t0 = time.time(), time.monotonic()
        gpu_stop = threading.Event()
        threading.Thread(
            target=launch.gpu_sampler,
            args=(gpu_stop, self.gpu, self.gpu_errors, t0, 5.0),
            daemon=True,
        ).start()
        try:
            self._start(args, environ, launcher)
            self._measure()
            self._collect()
        except BaseException as e:  # keep what was measured; the artifact says it failed
            self.err = f"{type(e).__name__}: {e}"
            if isinstance(e, life.Interrupted | KeyboardInterrupt):
                self.interrupted = e
            print("RUN FAILED:", self.err, file=sys.stderr)
        finally:
            gpu_stop.set()
            with life.interrupts_deferred() as late:
                leftover = self._stop()
        if late and self.interrupted is None:
            self.interrupted = life.Interrupted(late[0])
        if leftover:
            self.err = (
                self.err + "; " if self.err else ""
            ) + f"processes survived the stop: {leftover}"
        out = self._artifact(
            args, environ, before, mem_before, leftover, t_launch_wall, time.monotonic() - t0
        )
        suffix = f"-{opt.label}" if opt.label else ""
        path = PERF / f"{sc.name}{suffix}-{self.stamp}.json"
        path.write_text(json.dumps(out))
        print(path)
        if self.interrupted is not None:
            raise self.interrupted
        return path, self.err is None and "summary" in out and not self.placement_problems

    def _regime(self, mem_before: dict[str, Any], seconds: float) -> dict[str, Any]:
        mem_after = fsys.system_memory()
        after = self.vm.get("after") or (self._vm_snapshot() if self.vm.get("before") else None)
        ex = fsys.exclusion(self.vm.get("before"), after)
        regime = fsys.regime(mem_before, mem_after, seconds, exclude_pages=ex["excluded_pages"])
        regime["exclusion"] = ex
        if self.vm:
            regime["excluded_note"] = REGIME_NOTE
        if regime["swapping"]:
            print(
                "WARNING: the machine was swapping during this run; not an at-rest figure",
                file=sys.stderr,
            )
        return {"before": mem_before, "after": mem_after, **regime}

    def _artifact(
        self, args, environ, before, mem_before, leftover, t_launch_wall, seconds
    ) -> dict[str, Any]:
        sc, opt = self.sc, self.opt
        sampler, drive = self.sampler, self.drive
        samples = sampler.samples if sampler else []
        events = drive.events if drive else []
        hz = fp.clk_tck()
        log = self.run_dir / "app.log"
        out: dict[str, Any] = {
            "schema": SCHEMA,
            "scenario": sc.name,
            "description": sc.desc,
            "label": opt.label,
            "probe": self.probe,
            "placement": "visible" if opt.spot else "hidden",
            "undisturbed": not self.placement_problems,
            "placement_problems": self.placement_problems,
            "error": self.err,
            "git": launch.git_state(),
            "started": datetime.fromtimestamp(t_launch_wall).isoformat(timespec="seconds"),
            "machine": {
                "kernel": os.uname().release,
                "cpus": os.cpu_count(),
                "before": before,
                "after": {"sink_inputs": launch.sink_inputs(), "loadavg": os.getloadavg()},
                "memory": self._regime(mem_before, seconds),
            },
            "monitor": dataclasses.asdict(self.monitor) if self.monitor else None,
            "config": {
                "args": args,
                "window_size": list(self.size),
                "env": environ,
                "seconds": self.total,
                "settle": sc.settle,
                "interval": opt.interval,
                "clk_tck": hz,
                "skipped_actions": sorted(opt.skip_actions),
            },
            "plan_events": {
                "run": drive.plan_run if drive else 0,
                "planned": len(self.plan),
            },
            "marks_epoch": self.marks,
            "launch_epoch": t_launch_wall,
            "t_loaded": drive.t_loaded if drive else None,
            "events": events,
            "read": {
                "ticks": sampler.ticks if sampler else 0,
                "skipped": sampler.skipped if sampler else 0,
            },
            "samples": [
                {"t": s.t, "procs": {str(p): dataclasses.asdict(v) for p, v in s.procs.items()}}
                for s in samples
            ],
            "classes": self.classes,
            "threads": [
                {"t": x["t"], "ticks": {str(k): v for k, v in x["ticks"].items()}}
                for x in self.threads
            ],
            "gpu": self.gpu,
            "gpu_failed": self.gpu_errors[0]
            if self.gpu_errors
            else (None if self.gpu else "no GPU samples were taken"),
            "leftover_pids": leftover,
            "cgroup_removed": self.cgroup_removed,
            "probe_limits": PROBE_LIMITS if self.probe else [],
            "probe_data": self.probe_dump,
            "host_stats": self.host_stats,
            "inspect": self.inspected,
            "transitions": self.transitions,
            "log_tail": log.read_text(errors="replace").splitlines()[-40:] if log.exists() else [],
        }
        if self.err is None and drive is not None and samples:
            try:
                settle = drive.t_loaded + sc.settle
                summary = fr.summarize(samples, settle, hz)
                summary["gpu_mb"] = fsum.gpu_summary(
                    self.gpu, sampler.tree if sampler else [], settle
                )
                summary["host_threads_cpu_pct"], out["host_threads_partial"] = fsum.thread_cpu_pct(
                    self.threads, settle, hz
                )
                summary["classes_mb"] = fsum.class_summary(self.classes, settle)
                out["segments"], out["segments_dropped"] = fsum.segment_summaries(
                    samples, events, sc.segment_settle, hz
                )
                out["summary"] = {k: v for k, v in summary.items() if v is not None}
            except ValueError as e:
                out["summary_error"] = str(e)
        return out
