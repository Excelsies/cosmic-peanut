"""Resident-memory cost of the host's imports (Linux), each in a fresh interpreter.

    uv run --extra gtk python -m tools.footprint_imports            # prints a table, writes JSON

`isolated`: one interpreter per group, USS before and after only that import (what the group
costs alone, including what it pulls in). `cumulative`: the groups imported in order in one
interpreter (what each adds on top of the earlier ones, as the app loads them).
OPENBLAS_NUM_THREADS=1 is set as tidalviz.app does, so numpy's thread pool is not counted.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MB = 1024 * 1024
GI_PRELUDE = "import gi; gi.require_version('Gtk','3.0'); gi.require_version('WebKit2','4.1'); "

# group name -> statement
GROUPS: dict[str, str] = {
    "asyncio": "import asyncio",
    "aiohttp": "import aiohttp, aiohttp.web",
    "numpy": "import numpy",
    "jsonschema": "import jsonschema",
    "psutil": "import psutil",
    "dulwich": "import dulwich.porcelain",
    "watchfiles": "import watchfiles",
    "gi (PyGObject only)": "import gi",
    "Gtk3": GI_PRELUDE + "from gi.repository import Gtk",
    "WebKit2 4.1": GI_PRELUDE + "from gi.repository import WebKit2",
    "pywebview + gtk backend": GI_PRELUDE + "import webview; import webview.platforms.gtk",
    "Gst + GstApp": "import gi; gi.require_version('Gst','1.0'); gi.require_version('GstApp','1.0'); "
    "from gi.repository import Gst, GstApp; Gst.init(None)",
    "tidalviz.host": "import tidalviz.host",
    "tidalviz.app": "import tidalviz.app",
}


def uss_bytes() -> int:
    """Private clean + dirty bytes of this process, from /proc/self/smaps_rollup."""
    total = 0
    for line in Path("/proc/self/smaps_rollup").read_text().splitlines():
        if line.startswith(("Private_Clean:", "Private_Dirty:")):
            total += int(line.split()[1]) * 1024
    return total


def thread_count() -> int:
    return len(os.listdir("/proc/self/task"))


SNIPPET = """
import json, sys, os
sys.path.insert(0, {repo!r})
from tools.footprint_imports import uss_bytes, thread_count
rows = []
for name, stmt in {steps!r}:
    n0, u0 = len(sys.modules), uss_bytes()
    exec(stmt)
    u1 = uss_bytes()
    rows.append({{"group": name, "delta_mb": (u1 - u0) / {mb},
                  "uss_mb": u1 / {mb}, "modules_added": len(sys.modules) - n0,
                  "threads": thread_count(), "modules": len(sys.modules)}})
print(json.dumps(rows))
"""


def _run(steps: list[tuple[str, str]]) -> list[dict[str, float]]:
    env = {**os.environ, "OPENBLAS_NUM_THREADS": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    code = SNIPPET.format(repo=str(REPO), steps=steps, mb=MB)
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=REPO, check=True
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


def measure_in_fresh_interpreter(statements: list[str]) -> dict[str, float]:
    rows = _run([(s, GROUPS.get(s, f"import {s}")) for s in statements])
    return {
        "delta_mb": sum(r["delta_mb"] for r in rows),
        "modules_added": sum(r["modules_added"] for r in rows),
    }


def measure_cumulative(groups: list[str]) -> list[dict[str, float]]:
    return _run([(g, GROUPS.get(g, f"import {g}")) for g in groups])


def main() -> None:
    base = _run([("(interpreter + this module)", "pass")])[0]
    print(f"baseline interpreter USS {base['uss_mb']:.1f} MB, {base['modules']} modules")
    isolated = {g: _run([(g, s)])[0] for g, s in GROUPS.items()}
    cumulative = measure_cumulative(list(GROUPS))
    print(
        f"\n{'group':28} {'isolated MB':>12} {'cumulative +MB':>15} {'+modules':>9} {'threads':>8}"
    )
    for c in cumulative:
        i = isolated[str(c["group"])]
        print(
            f"{c['group']:28} {i['delta_mb']:12.1f} {c['delta_mb']:15.1f} "
            f"{c['modules_added']:9.0f} {c['threads']:8.0f}"
        )
    print(
        f"\nall groups: USS {cumulative[-1]['uss_mb']:.1f} MB, {cumulative[-1]['modules']:.0f} modules"
    )
    out = REPO / ".tmp" / "perf" / "misc" / "imports.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"baseline": base, "isolated": isolated, "cumulative": cumulative}))
    print(out)


if __name__ == "__main__":
    main()
