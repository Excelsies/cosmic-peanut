"""Footprint harness: memory, CPU, startup and visualizer-switch numbers of the real app.

Linux only to run (it reads /proc, drives Hyprland and starts the GTK app); importing it is safe
elsewhere. Run through uv with the GTK extra:

    uv run --extra gtk python -m tools.footprint list
    uv run --extra gtk python -m tools.footprint run hidden-capture          # hidden, one artifact
    uv run --extra gtk python -m tools.footprint batch hidden-idle hidden-capture --repeat 3
    uv run --extra gtk python -m tools.footprint spread .tmp/perf/hidden-capture-base*.json
    uv run --extra gtk python -m tools.footprint compare --base A1 A2 A3 --new B1 B2 B3

Headline metric: ``anon_mb.total.mean`` (Pss_Anon + SwapPss). Resident PSS/USS spread 80-120 %
between identical runs on a machine that reclaims or swaps, so they are reported but never the
default; ``compare`` takes sets of at least ``--min-repeats`` (3) artifacts per side, prints the
spread of each side, and fails on ``anon_mb.total.mean=15%`` unless told otherwise.

Every run starts its own app instance on an isolated data dir (``--home``, and XDG data, config,
state and cache dirs under the run's work dir), finds the whole process tree (host, WebKit web and
network processes, helpers), samples it, stops it and writes one JSON artifact under
``.tmp/perf/``. **Windows are hidden by default** (``special:cpperf``, never shown). A visible run
needs ``--allow-visible --monitor NAME``: the window goes to the workspace that monitor already
shows, which must be empty, at ``--size WxH`` or ``--size full`` (default 1280x720); nothing is
switched and the window never takes focus (see footprint_hypr.py).
One run at a time (a lock on ``.tmp/perf/.lock``); SIGTERM/SIGHUP stop the app before exiting.
A run that fails, is partial, leaves processes behind or disturbs our window's placement is
written with ``error`` / ``leftover_pids`` / ``undisturbed: false`` and **no summary**;
``compare`` and ``spread`` refuse such artifacts. Sound is never audible: the player's output is
``fakesink``. See ``tools/footprint_app.py`` for what perturbs a measurement.
"""

import argparse
import dataclasses
import json
import sys
from pathlib import Path

from tools import footprint_hypr as hypr
from tools import footprint_life as life
from tools import footprint_report as fr
from tools import footprint_scenarios as scn
from tools.footprint_run import Options, Run

REPO = scn.REPO
PERF = scn.PERF
SCHEMA = fr.SCHEMA


def run_scenario(sc: scn.Scenario, opt: Options) -> tuple[Path, bool]:
    """Run one scenario; returns (artifact path, ok). Never leaves the app running."""
    return Run(sc, opt).execute()


# ---- CLI ---------------------------------------------------------------------------------------


def parse_env(items: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for it in items:
        k, sep, v = it.partition("=")
        if not sep:
            raise SystemExit(f"--env expects KEY=VALUE, got {it!r}")
        out[k] = v
    return out


def options_from_args(args: argparse.Namespace, label: str) -> Options:
    return Options(
        label=label,
        seconds=args.seconds,
        env=parse_env(args.env),
        app_args=args.app_arg,
        launcher_args=args.launcher_arg,
        probe=True if args.probe else None,
        tracemalloc=args.tracemalloc,
        blank_page=args.blank_page,
        skip_actions=set(args.skip_action),
    )


def cmd_run(args: argparse.Namespace) -> int:
    table = scn.scenarios()
    names: list[str] = args.scenarios
    unknown = [n for n in names if n not in table]
    if unknown:
        raise SystemExit(f"unknown scenario(s) {unknown}; try `list`")
    if args.allow_visible != bool(args.monitor):
        raise SystemExit("--allow-visible and --monitor NAME go together (no default monitor)")
    for n in names:  # a run shorter than its plan can never execute the plan
        plan = scn.without_kinds(table[n].plan() if table[n].plan else [], set(args.skip_action))
        need = scn.min_seconds(plan)
        if args.seconds is not None and args.seconds < need:
            raise SystemExit(
                f"{n}: plan needs at least {need:g} s after the load, --seconds is {args.seconds:g}"
            )
    refused = [n for n in names if table[n].needs_visible and not args.allow_visible]
    if refused:
        raise SystemExit(
            f"{refused} only mean something with a visible window: --allow-visible --monitor NAME"
        )
    if args.size and not args.allow_visible:
        raise SystemExit("--size is for visible runs (--allow-visible --monitor NAME)")
    PERF.mkdir(parents=True, exist_ok=True)
    try:
        with life.RunLock(PERF / ".lock"), life.interrupts_raise():
            spot = None
            if args.allow_visible:
                try:
                    spot = hypr.visible_spot(args.monitor, args.size or "1280x720")
                except (ValueError, RuntimeError) as e:
                    print(f"refusing: {e}", file=sys.stderr)
                    return 2
            for rep in range(args.repeat):
                for n in names:
                    sc = table[n]
                    if args.seed:
                        sc = dataclasses.replace(sc, seed={**sc.seed, **json.loads(args.seed)})
                    label = args.label + (f"r{rep + 1}" if args.repeat > 1 else "")
                    opt = dataclasses.replace(options_from_args(args, label), spot=spot)
                    _, ok = run_scenario(sc, opt)
                    if not ok:
                        print(f"stopping: {n} did not produce a valid run", file=sys.stderr)
                        return 1
    except life.LockHeld as e:
        print(e, file=sys.stderr)
        return 3
    except life.Interrupted as e:
        print(f"interrupted ({e}); the app was stopped", file=sys.stderr)
        return 130
    return 0


def cmd_list(_: argparse.Namespace) -> int:
    for sc in scn.scenarios().values():
        where = "needs --allow-visible" if sc.needs_visible else "hidden by default"
        print(f"{sc.name:15} {sc.seconds:6.0f}s {where:22} {sc.desc}")
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    try:
        fail_on = fr.parse_fail_on(args.fail_on) if args.fail_on else dict(fr.DEFAULT_FAIL_ON)
        res = fr.compare_sets(
            [Path(p) for p in args.base],
            [Path(p) for p in args.new],
            fail_on,
            args.min_repeats,
            args.allow_different_scenarios,
        )
    except (fr.ArtifactError, KeyError, ValueError, OSError) as e:
        print(f"refusing to compare: {e}", file=sys.stderr)
        return 2
    print(fr.format_set(res, args.only))
    for w in res.warnings:
        print(f"WARNING: {w}", file=sys.stderr)
    bad = [r.name for r in res.rows if r.regressed]
    if bad:
        print(f"\nREGRESSED: {', '.join(bad)}", file=sys.stderr)
        return 1
    return 0


def cmd_spread(args: argparse.Namespace) -> int:
    try:
        sp = fr.spread(fr.load_set([Path(p) for p in args.runs]))
    except (fr.ArtifactError, ValueError, OSError) as e:
        print(f"refusing: {e}", file=sys.stderr)
        return 2
    print(f"{'metric':54} {'mean':>10} {'min':>10} {'max':>10} {'range %':>8}")
    for name, s in sp.items():
        if args.only and args.only not in name:
            continue
        print(f"{name:54} {s.mean:10.2f} {s.low:10.2f} {s.high:10.2f} {s.rel_range_pct:8.1f}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tools.footprint", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "batch"):
        r = sub.add_parser(name, help="run scenarios (batch: several, stops at the first failure)")
        r.add_argument("scenarios", nargs="+" if name == "batch" else 1)
        r.add_argument("--repeat", type=int, default=1)
        r.add_argument("--seconds", type=float, help="override the scenario's duration")
        r.add_argument("--label", default="")
        r.add_argument("--env", action="append", default=[], help="KEY=VALUE for the app")
        r.add_argument("--app-arg", action="append", default=[], help="extra tidalviz argument")
        r.add_argument("--launcher-arg", action="append", default=[], help="footprint_app option")
        r.add_argument("--seed", help="JSON merged into the isolated settings.json")
        r.add_argument(
            "--allow-visible", action="store_true", help="show the window (needs --monitor)"
        )
        r.add_argument("--monitor", help="monitor for a visible run (no default)")
        r.add_argument("--size", help="visible window: WxH or full (logical pixels; 1280x720)")
        r.add_argument("--probe", action="store_true", help="inject the timeline probe")
        r.add_argument("--tracemalloc", action="store_true")
        r.add_argument(
            "--skip-action", action="append", default=[], help="leave a planned action kind out"
        )
        r.add_argument("--blank-page", help="load this URL (e.g. about:blank) instead of the shell")
        r.set_defaults(fn=cmd_run)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    c = sub.add_parser("compare", help="compare two sets of repeats on anon memory (default)")
    c.add_argument("--base", nargs="+", required=True)
    c.add_argument("--new", nargs="+", required=True)
    c.add_argument("--min-repeats", type=int, default=3)
    c.add_argument("--allow-different-scenarios", action="store_true")
    c.add_argument("--fail-on", action="append", default=[], metavar="METRIC=TOL")
    c.add_argument("--only", default="", help="show only metrics containing this text")
    c.set_defaults(fn=cmd_compare)
    s = sub.add_parser("spread")
    s.add_argument("runs", nargs="+")
    s.add_argument("--only", default="")
    s.set_defaults(fn=cmd_spread)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
