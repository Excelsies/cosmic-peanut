# Notes: decisions and measurements

Newest first within each milestone. Numbers are from the dev machine unless stated
(Apple M4 Pro, macOS 26.6) — the PRD's reference machine is an M1 MacBook Air.

## Drawing at the monitor's real scale (2026-12-24)

On Hyprland, Auto and the lower qualities cap the canvas at the monitor's real scale instead of
GTK's rounded-up one: 3840x2160 instead of 5120x2880 on DP-1 (scale 1.5). High keeps the full size.
HDMI-A-1 (scale 1) draws 2560x1440 either way.

Measured on screen, one session per monitor, machine in use and swapping:

| | DP-1, Auto | DP-1, High | HDMI-A-1, Auto and High |
| --- | --- | --- | --- |
| Bars, GPU memory web + host | 866-977 MiB | 1211 MiB | 435 MiB |
| Undertow | 1258 MiB | 1388 MiB | 609 MiB |
| Laminar | 1186-1198 MiB | 1226 MiB | 574 MiB |
| Steady state | 31 fps, p99 33 ms | same | 60 fps, p99 18-19 ms |

- **High is not the old version:** it draws the old canvas size, on a branch that also frees memory
  when hidden. The saving differs widely between visualizers, and two Bars readings on Auto differ
  by 111 MiB.
- **Dropped frames:** one in 13 readings on DP-1, none on HDMI-A-1.
- **Whole app against the version without this and the hidden unload**, hidden windows, two runs
  each, regular memory (Pss_Anon + SwapPss) / GPU. DP-1 is emulated here by its pixel sizes:

  | | Before | After |
  | --- | --- | --- |
  | 2560x1440, web process ended | 294-304 MB / 435-469 MiB | 108-118 MB / 88 MiB |
  | DP-1 sizes, web process ended | 298-318 MB / 1046-1104 MiB | 118-120 MB / 240 MiB |
  | 2560x1440, Bars shown | 204-206 MB / 324-341 MiB | 206-208 MB / 325-341 MiB |
  | DP-1 sizes, Bars shown | 194-198 MB / 1061 MiB | 190-198 MB / 884 MiB |

- **Switching** (20 switches; DP-1 has two runs, the second with a warm shader cache):

  | | DP-1 | HDMI-A-1 |
  | --- | --- | --- |
  | `getContext`, median / max ms | 1 / 6 and 1 / 11 | 1 / 6 |
  | Worst gap while loading, median / max ms | 80 / 369 and 40 / 93 | 20 / 59 |
  | New plugin's missed frames in 20 fades | 13 and 20 | 4 |

  The first DP-1 run's long gaps are in `linkProgram` (124-339 ms for Blaze, Tie-Dye, Skull Trip,
  Eclipse and Marbling, 1-14 ms in the other DP-1 runs), only for plugins that test copy had never
  loaded. That fits a cold shader cache; no cold run was made on purpose to prove it. So the first
  load of a visualizer on a machine can still freeze the picture for 0.1-0.4 s.

## Visualizer switch, measured on screen (2026-12-23)

`tools.footprint` with the window visible, sound off, built-in list stepped with `n`; 140 switches on
two monitors, before the fixes below. The machine was in use (load 2-9, swapping), so single figures
are approximate; the pattern held in all seven runs. Shader cache warm unless stated.

| | DP-1, 3840x2160 at 30 Hz, scale 1.5 | HDMI-A-1, 2560x1440 at 280 Hz, scale 1 |
| --- | --- | --- |
| Steady state, all 20 visualizers, full window | 31 fps, p95 33 ms | 60 fps, p95 18-19 ms, 0 missed |
| Canvas at full window | 5120x2880 (`dpr` 2) | 2560x1440 |
| GPU memory, web process | 737-1173 MB | 340-510 MB |
| Freeze while a WebGL plugin loads | 50-250 ms, nearly every switch | same |
| New plugin held near 30 fps after ready | hidden by the monitor's own rate | 923-1035 ms, 60 of 60 switches |

- **The freeze is `getContext`.** Creating the new iframe's WebGL context blocks the one web process
  main thread, so the old plugin and the shell stop too. The cost sits 1-13 ms above a multiple of
  50 ms (50 to 200, about equally often) and does not depend on window size, monitor, context
  attributes or live contexts. 2D plugins cost 0-3 ms.
- **A cold shader cache adds a synchronous compile** at the first link-status read: Tetraballs 841 ms,
  Skull Trip 311, Eclipse 104, Blaze 79. Warm: under 10 ms.
- **The hold** is WebKit's limit on a never-clicked iframe; the click waited for the SDK's first perf
  report at 1 s.
- **Crossfade:** two plugins drawing at once drop one or two frames a switch on DP-1 and none on
  HDMI-A-1 once both run at 60. With `ease` on both layers the combined coverage fell to 0.75 at
  440 ms.
- **Ruled out:** quality-controller resizes after a switch (0 in 140) and removing the old iframe.
- **DP-1 drew 1.78x the panel's pixels:** GTK 3 has no fractional scale, so scale 1.5 becomes
  `dpr` 2 and Hyprland scales the result down. Auto now draws the panel's own pixels; see "Drawing
  at the monitor's real scale".

**What changed**
- **No wait in `getContext`:** the host sets `ANGLE_FEATURE_OVERRIDES_ENABLED` to
  `disableNativeParallelCompile` on NVIDIA. ANGLE calls `glMaxShaderCompilerThreadsKHR` for every
  context, and the driver (620.85.02) answers by sleeping in 50 ms steps until its compiler threads
  have stopped. Hidden, 54 contexts each way: median 103 -> 1 ms, max 203 -> 22. WebGL then has no
  `KHR_parallel_shader_compile`. It is an ANGLE debug switch; without it the wait returns.
- **Early click:** see "Throttle click" below. The new plugin runs at 60 fps from ready.
- **Crossfade:** opaque, the old frame stays whole under the new one, which brings the backdrop
  (coverage 1.0). Transparent, the old frame leaves on `cubic-bezier(0.2, 0, 0.2, 0.1)`: at least
  0.90, and it stays visible longer behind a sparse picture (0.58 half way, was 0.20). WebKitGTK
  ignores `mix-blend-mode: plus-lighter` on composited layers.
- **A second switch waits for the fade.** The ready frame is paused and promoted when the fade ends,
  up to ~1.4 s after the press; a burst shows only the last one. Dropping the oldest frame at once
  left 0.12-0.24 coverage. Never more than 3 frames are alive, 2 drawing. Two frames fading out at
  once was tried: more code, and it paused the wrong one.
- **Refresh rate:** not read while hidden, read again on show and after a move. A special workspace
  opens on the focused monitor, so the 30 Hz cap of DP-1 used to stay for 1-1.5 s after a return.
- **Keyboard focus:** the shell takes focus back after the click also when the window itself is
  unfocused, where no `blur` arrives.

**Result**, same runs repeated with the fixes (two full-window runs a side, load 8-15):

| Per switch | DP-1 before | DP-1 after | HDMI-A-1 before | HDMI-A-1 after |
| --- | --- | --- | --- | --- |
| `getContext`, median / max ms | 103 / 202 | 3 / 43 | 103 / 213 | 2-6 / 56 |
| Worst gap while loading, median ms | 126 | 52 | 114 | 24-36 |
| New plugin at 60 fps after ready | - | - | 1000 ms | 0 ms |
| New plugin's missed frames in 20 fades | 21-43 | 36-39 | 607 | 4-9 |
| Process memory, mean MB | 213 | 207 | 218 | 223 |
| GPU memory, web process, mean MiB | 1142 | 1166 | - | - |

- What still stalls is the new plugin's own set-up: 100-166 ms for Undertow, Orbit and Tentacube on
  DP-1. Not profiled.
- GPU memory rises during a fade and falls back within 4 s. HDMI-A-1: +76 MiB for one switch, +118
  for a double one; DP-1: +530-650 and +830.
- At 30 Hz a busy fade can report 21-23 fps, which reads as throttled, so the host sends a click that
  cannot help. One early click also goes out at launch, before the refresh rate is known. Harmless.

## Linux: transparent window under a user GTK stylesheet (2026-12-07)

**Machine:** Ubuntu 26.04, GNOME Shell 50 on Wayland, GTK 3.24, WebKitGTK 2.52, with a full theme
imported from `~/.config/gtk-3.0/gtk.css`.

pywebview clears the window background at application priority (600). A stylesheet in
`~/.config/gtk-3.0/gtk.css` loads at user priority (800), so a theme that colours `.background`
left the window opaque and *Transparent background* showed the theme colour, not the desktop.
`window_gtk.force_transparent_background` adds a provider at user priority + 1 to the window, its
scrolled window and the web view; a provider on a widget's own style context styles that widget
only. Measured by rendering an empty window with `Gtk.Widget.draw`: the centre pixel went from
`rgba(18, 15, 26, 255)` to `rgba(0, 0, 0, 0)`.

Client-side decorations (GNOME; Hyprland decorates server-side): turning *Borderless* on while
running removes the title bar. A window **launched** borderless has no decoration to bring back:
turning the option off insets the content by the shadow width and shows no title bar until the
next launch. Not fixed.

## Memory footprint pass (2026-11-21)

Fork only. Linux dev machine (WebKitGTK, Hyprland), window on a hidden special workspace, sound to
a `fakesink`, every run in its own XDG dirs. The visible-window runs are in the section above.

- **Tool:** `uv run --extra gtk python -m tools.footprint run <scenario> --label <l>` samples the
  host, the WebKitWebProcess and the WebKitNetworkProcess from `/proc/<pid>/smaps` and writes a JSON
  artifact under `.tmp/perf/`; `… compare --base <label> --new <label>` needs 3 repeats a side and
  exits 1 on a regression (default: total `anon_mb` +15%). A run fails, with no artifact, when a
  process goes away, a scripted step does not run or more than 5% of the samples cannot be read.
  The control socket path must fit `AF_UNIX` (108 bytes), so a deeply nested checkout fails.
- **Metric: `anon_mb` = Pss_Anon + SwapPss.** It repeats within 0.4–2.4% on a quiet machine. PSS
  alone moved 125% between repeats of the same tree while the machine was swapping, so it is not
  used. A run taken while the machine swaps (> 100 swap pages/s or memory PSI ≥ 2.0) is flagged and
  `compare` warns when the two sides differ.
- **Baseline (quiet machine, 3 repeats):**

  | Scenario | Total | Host | Web | Network | CPU, one core | Threads |
  | --- | --- | --- | --- | --- | --- | --- |
  | idle (`synthetic:silence`) | 170.8 MB | 92.7 | 55.0 | 23.0 | 1.4% | 55 |
  | capture | 174.2 MB | 95.7 | 56.1 | 22.3 | 1.6% | 54 |
  | player, playing | 173.1 MB | 95.6 | 55.2 | 22.3 | 2.6% | 69 |

- **About 46 MB of that is zero-filled pages** (bmalloc's 2 MB blocks, JIT reservations) that the
  kernel drops without swap I/O. After `memory.reclaim` on the app's own cgroup (`hidden-reclaim`)
  the total is ~124 MB: host 78.5, web 36.8, network 9.4. Readings of 127–137 MB taken under memory
  pressure were this figure, not the baseline.
- **Where it goes:** a blank page in the same window is 157.9 MB, so the shell and Bars add ~16 MB.
  Other visualizers, same setup: Cosmic Peanut 178.6, Laminar 180.0, Orbit 183.4, Tentacube 190.9.
  `tracemalloc` sees 31 MB of the host's ~79 MB anonymous memory; numpy buffers are 2.65 MB.
  Imports, by cumulative cost in a bare interpreter: aiohttp 11.6 MB, pywebview with GTK 8.2,
  numpy 5.6, Gtk 5.0, asyncio 4.5, Gst 2.6 (8.9 alone), jsonschema 2.2, psutil 0.7, watchfiles 0.6.
- **Change: GStreamer loads on the first use of the player.** `engine_available()` answers from the
  installed typelibs; `Host._set_source` loads the engine in a thread. Old tree against new, 3
  interleaved repeats, both sides swapping: host 83.0 → 80.4 MB (−2.6), total after reclaim
  124.3 → 121.4 (−2.9). Selecting the player later adds ~6.7 MB to the host. A launch with a file
  reaches its first block in 0.22 s on both trees. A load failure sends the fixed status "The file
  player could not start: GStreamer would not load"; the reason is logged, not sent
  (`docs/protocols.md` §4). `libgstreamer` is mapped either way (WebKitGTK links it); the Gst
  typelibs are not.
- **Change: scan memory goes back after a scan.** A scan worker idle for 5 s drops its
  `Discoverer` and the host calls `malloc_trim(0)` (`tidalviz.memory`, glibc only, one at a time).
  1,106-track queue, 5 interleaved pairs, all swapping: host 129.2 MB (6.8% spread) → 121.6 (5.4%),
  **−7.5 MB**, every pair lower (−2.1 to −14.5). A 3-pair set in mixed regimes gave −3.1. In a
  341 s playback run with 7 track changes the 4 trims took 0.1–0.7 ms; the largest block gap within
  1 s of a trim was 10.8 ms and 42.8 ms overall (startup), event-loop lag 1.0 ms. Idle scan workers
  make 0 voluntary switches in 60 s.
- **Measured and left alone:** the demo loop buffer (1.46 MB); jsonschema, psutil and watchfiles
  (3.5 MB together, each needed at start); WebKit's cache model (`document_viewer`: 170.6 MB, no
  change); `JSC_jitMemoryReservationSize=33554432` (no change); `MALLOC_ARENA_MAX=1` (−22 MB with
  the big queue, +18 MB without).
- **Rejected after the visible runs:** `WEBKIT_DISABLE_DMABUF_RENDERER=1` (23 MB less hidden, but
  Orbit draws at 8-9 fps instead of 31 and anonymous memory rises when visible) and `Malloc=1`
  (13-21 MB less hidden, nothing gained visible). Unloading the visualizer while the window is
  hidden would save 4-19 MB by plugin at the cost of a reload on show; not done.
- **Hidden CPU, host process, 60 s each** (ms of CPU per second; the hop rate is 93.7/s in every
  state and no frame is published while hidden):

  | State | Host | player thread | analysis thread |
  | --- | --- | --- | --- |
  | player, playing | 25.5 | 7.7 | 9.2 |
  | player, paused | 13.0 | 4.2 | 6.8 |
  | player, empty queue | 10.7 | 2.5 | 6.3 |
  | `synthetic:silence` | 12.5 | — | 6.7 |
  | `synthetic:demo` | 15.3 | — | 10.2 |

  Paused costs what silence costs: the player sends a silence block every hop (above, "Silence
  blocks") and analysis keeps running while hidden by the 2026-10-11 decision. Stopping analysis
  while hidden would save about 1 point of a core and make the beat tracker lock again on show; not
  done.
- **Change: settings are written by a worker thread** (`tidalviz.settings_writer`, on from
  `Host.start`; `Host.stop` flushes). `atomic_write_json` waits for an `fsync`, 6–14 ms here
  (btrfs on NVMe, whatever the payload), and ran on the asyncio loop for every `select`, `params`,
  shell setting and `setSource`. Same 19-switch sequence driven through the shell, hidden, old tree
  against new, 2 runs each: save time on the loop 14.3 ms median (28.8 max) → 0.02 (0.05); largest
  loop lag within 0.5 s of a switch 13.4 ms median → 0.8; `select` to the first plugin request
  14.6 ms → 0.6. 18 changes, 18 writes, in order; 30 selects 20 ms apart then quit leave the last
  one on disk. A quit 0.3 ms after a change keeps it. A process killed by a signal within a few
  milliseconds of a change loses that change (the file stays the previous valid JSON, no temp file
  left); the app installs no signal handlers. A write that fails logs one warning and the next
  change is saved. The idle writer thread makes 0 switches in 120 s.
- **Other loop stalls seen in those runs, not changed:** a 4–8 ms step of the HTTP handler on some
  switches is one `os.sendfile` call (aiohttp 3.14.3 sends bodies with `loop.sendfile`, on the loop
  thread) waiting in the kernel with ~0.1 ms of CPU, on 13–22 KB files that otherwise take
  0.02–0.04 ms. It was 5 of 668 calls while the measuring hook wrote its own file every 15 s and
  0 of 411 (max 0.44 ms) with that off, also with the page cache evicted first, so it may be the
  measurement. Not GC (one gen-2 collection per run, 6–7 ms, at start; gen 0 median 0.04 ms),
  not Python code, not the GIL. The first `_stats_loop` tick takes 4–8 ms once per launch
  (`monitor_refresh_hz` importing on first use); later ticks stay under 2 ms. Overall loop lag p99
  is 0.1 ms.
- **Reloading a visualizer re-fetches files:** `/r/` is `no-cache`, so its JavaScript modules are
  revalidated (304) and its `.vert`/`.frag`/`.glsl` files and the `/v/` page come back as full
  200s; `/sdk/` and `/lib/three/` (immutable) are not asked for again. A switch makes 1–21
  requests over 5–240 ms. Whether this shows as stutter is unmeasured.
- **Startup, hidden, machine under load:** imports 0.34 s, host started 0.43, window shown 0.90,
  shell loaded 1.17. Peak ~340–380 MB in the first 5 s, mostly file pages. No growth over a
  10-minute hidden player run.

## Local-file player (2026-11-19)

The `player` source ("Files") plays local audio files and feeds the analysis the samples it sends
to the output. Contracts: `docs/protocols.md` §2 (`Transport`, `QueueControl`, `PlayerSource`) and
§4 (`transport`, `playerOpen`, `playerSelect`, `playerClear`, `nowPlaying`, `queue`). Measured in a
spike (`.tmp/player-spike`, throwaway) before this was written:

- **Engine:** GStreamer in-process through PyGObject. `playbin3` → `tee` → output sink and an
  `appsink sync=true` branch (48 kHz stereo F32, `audiobuffersplit` to 512-frame blocks). The
  appsink blocks and the sink's audio are the same stream, so there is no capture latency to
  align: the click grid of a file arrived within 0.1 ms of itself as onsets (`test_clicks_in_a_file…`).
- **`pulsesink`, not `pipewiresink`:** the latter played a track at the wrong speed after a
  sample-rate change and dropped audio at start. What `pulsesink` does when its output goes
  away is measured below. The spike also noted a repeating error (~130 a second) after a sink loss;
  its conditions were not recorded and were not reproduced (one error in 3 s here), so no rate is
  claimed. The player stops the pipeline on the first output error either way.
- **Losing the output (measured 2026-11-19, digital silence on a temporary null sink, pipewire-pulse
  on PipeWire):** a plain `pulsesink device=<sink>` whose sink is unloaded is *moved* by PipeWire to
  the default output and keeps playing, with no bus message at all (also with only
  `media.role=Music`). A bus ERROR (`pa_stream_writable_size() failed: Entity killed`, once, not
  repeating) arrives only when the stream carries `node.dont-reconnect=true` in `stream-properties`
  (with or without `node.dont-fallback`), once, not repeating in the 3 s watched. `pactl kill-sink-input` is refused by pipewire-pulse, so
  killing the stream that way could not be tried. The player sets no stream properties, so it follows the
  default output (the intended behaviour for a player); the `OUTPUT_FAILED` path is for errors the
  output does report (server gone, a pinned stream) and for a stream that stops delivering audio
  (5 s stall).
- **One worker thread, no GLib loop, no signal handlers:** `set_state(NULL)` from a streaming-thread
  handler deadlocked. The worker pulls with `try_pull_sample` and polls the bus; `GstApp` must be
  imported or the appsink has no methods.
- **Silence blocks** while nothing plays: a source that goes quiet freezes the visuals on the last
  loud frame (nothing tells the pipeline), a block of zeros every hop reports silence like a
  captured app that paused.
- **Preflight:** `Discoverer` OK with an audio stream. `playbin3` posts no error for `.db`/`.exe`
  (stuck in READY→PLAYING) and plays a `.jpg` with no audio and no EOS, hence the preflight plus a
  5 s first-block timeout. Walking a folder by extension first saves ~100 ms per cover image.
- **Tags** come from the discoverer, not bus TAG messages (incremental; one leaked the previous
  track's album). 1,106 real files: 30 s on one thread, 4–8 s on 4–8; the player uses four.
  Durations are the discoverer's: off by up to ±10 s for VBR MP3 without a seek table, so the end
  of a track is the EOS. Seeks are accurate (key-unit seeks landed 0.6–1.4 s early in WMA).
- **Per block:** PyGObject copies ~4 KB into a `bytes` per pulled block, so the path allocates
  (5.3 KB peak per block here, `tracemalloc`); `GstBackend.pull` is the one place to swap for a
  pipe reader (`fdsink` → pipe → `readinto`, 64 B per block in the spike).
- **Decision (2026-11-19): the player's sample hand-off is an exception to "hot paths allocate
  nothing per frame".** The copy is transient: retained memory levels off (~10 KB over 14,000
  blocks, the worker-loop test pins the slope). A 15-minute run of 24 tracks on a null sink (host
  on the dev Linux machine, load average 7–14 from other work) had 0 gaps over 100 ms in 84,553
  blocks, 23 over 50 ms, 78 ms at most, at 7.2% of one core with no RSS growth. Switch to the pipe
  reader if a run shows pauses, or before offering the player upstream.
- **Not done:** gapless (~35 ms gap on a plain state change), shuffle, repeat, volume, cover art,
  MPRIS and media keys.
- **Checked on a real sink** (`pulsesink:tidalviz_test`, a temporary null sink, default sink
  verified unchanged): the stream linked to the null sink only, position tracked wall time
  (1.97 s after 2.0 s), the click grid played.

## Free memory when hidden (2026-12-23; host memory 2026-12-24)

- **Linux ends the web process, macOS unloads the plugins.** Disposing the plugin iframes left
  Bars' GPU memory in place; ending the process frees all of the web process's memory, with public
  API. macOS would need a private call, so it keeps the shell-side unload (docs/protocols.md §4).
- **Measured** (NVIDIA, hidden window, real Hyprland watcher, 5 s setting, player playing to a
  fake sink, 25 returns per run; RAM is Pss_Anon + SwapPss of the web process, GPU is its
  `nvidia-smi pmon` figure):

  | Drawn | Visualizer | Web RAM / GPU shown | While ended | First draw after show, median (max) |
  | --- | --- | --- | --- | --- |
  | 2560x1440 | Bars | 70 MB / 253 MiB | 0 / 0 | 296 (519) ms |
  | 2561x1440 | Undertow | 100 MB / 324 MiB | 0 / 0 | 352 (447) ms |
  | 3840x2160 | Bars | 67 MB / 532 MiB | 0 / 0 | 387 (571) ms |
  | 3840x2160 | Undertow | 88 MB / 466 MiB | 0 / 0 | 349 (437) ms |

  The host keeps its own GPU memory (72-168 MiB, by window size). No audio gap over 60 ms.
- **On screen** (2026-12-24, 5 s setting, three long hides per monitor): each ended the web process
  and reloaded once on show, at the right canvas size. What stayed was the host's: 98-114 MiB of GPU
  memory on DP-1, but 212 on HDMI-A-1, where it rose from 72 on hiding. The cause of that rise is
  not known; the test hides a window by moving it to a special workspace. Time to the first draw was
  not recorded on screen.
- **The host limits itself to four malloc arenas** (`memory.limit_arenas`, glibc only; a user's
  `MALLOC_ARENA_MAX` wins). Without a limit the host grows with every page load: each of its threads
  gets an arena of its own (24 in all) and freed memory stays there, which `malloc_trim` hands back
  only in part. The threads are mostly the asyncio default executor serving static files (8 to 28).
  Over 60 returns glibc's free bytes go from 40 to 82 MB while bytes in use rise 5 MB. Capping the
  executor at 4 threads leaves 24 arenas and about 60% of the growth. 2 s after ending the web
  process the host also trims (about 1 ms).
- **Host memory** (Pss_Anon + SwapPss, one run each unless noted, hidden window, 1 s setting, player
  playing; "before" is the same tree without the arena limit and the trim):

  | | Before | After |
  | --- | --- | --- |
  | Start-up, 2560x1440 | 101 MB | 91-103 MB |
  | Shown for 12 s | 116-118 MB | 98-119 MB |
  | 2560x1440, hidden after 1 / 30 / 60 / 85 returns | 114 / 156 / 166 / 175 MB | 97 / 105 / 111 / 115 MB |
  | 3840x2160, hidden after 25 returns | 164 MB | 91 MB |
  | Three minutes shown, a switch every 10 s, at the end (3 runs each) | 108-122 MB | 98-118 MB |

  The saving shows over hides and shows; three minutes shown show little of it. First draw after a
  show, median (max): 252 (292) before and 258 (332) ms after at 2560x1440, 261 (286) and 270 (335)
  ms at 3840x2160. Analysis p50 0.12 ms and p99 0.3 ms both ways. With 8 threads allocating flat
  out, analysis p99 is about 0.6 ms with four arenas and 0.45 ms without a limit.
- **What still grows:** 19 MB between return 1 and return 85, slowing. About 30-50 KB a return is
  memory in use, by native code that runs only with the real window: Python's objects stay flat,
  and the host without GTK or WebKit rises slowly, 20 to 22-23 MB in use from 100 to 1300 shell
  connects.

- **Left out: WebKit's own memory limit** (`WebKitMemoryPressureSettings`), which releases what the
  web process keeps after switches while the window is shown. It compares the process's resident set
  with the limit at every poll, and that number follows paging: 52-211 MB for Bars alone, 90-232
  after 20 switches, so no limit tells the two apart. A release at every 300 s poll does free memory
  (six minutes after 20 switches, web GPU 356 -> 168 MiB at 2560x1440 and 688 -> 356 at 3840x2160,
  one or two hidden runs each), but all six releases seen in Bars came with a frame gap of 27-93 ms.
  Without it, ten minutes of Bars had no gap over 45 ms.
- **Hang recovery can fire on a busy machine:** in three hidden runs beside other heavy work and
  swapping, one of them without the limit above, the shell of a healthy visualizer sent no
  heartbeat for 2 s (Halo twice, Bars once). So a visualizer's first hang only restarts the web
  process with it still active; it is disabled when it freezes again within 60 s
  (docs/protocols.md, "Hang recovery"). Two such stalls of one visualizer within a minute still
  disable a healthy one until it is enabled again.

### Arena count and skipped analysis hops

A skipped (dropped) hop is picture data: analysis fell behind and went straight to the newest
10.7 ms of audio, or a finished frame was replaced before the web view took it. The sound does not
pass through analysis: the sink has its own GStreamer branch and thread.

Fewer arenas mean more threads wait for each other when one stalls inside an arena, for instance on
a page that has to come back from swap. Runs of 3 minutes at 2560x1440, scale 1, player playing;
each figure is one run's skipped hops:

| Case | No limit | 2 arenas | 4 arenas (shipped) | 8 arenas |
| --- | --- | --- | --- | --- |
| Ordinary use | 0 in 13 runs | 0 in 9 runs, 30 in one | 0, 0, 0 | - |
| Library scan (2,000 files, rescanned while playing) | 0, 0, 0 | 0, 0, 0 | 0, 0, 1 | - |
| Opening that folder every 20 s | 0, 0, 0 | 0, 0, 0 | 1, 0, 0 | - |
| Host's own memory paged out every second | 2, 3, 9 | 17, 14, 14 | 4, 4, 3 | 7, 4, 6 |

- **Two arenas skip more hops when memory is short.** The run with 30 (rising steadily, longest
  wait between audio blocks 54 ms against 12-20 ms in the others) was on a machine swapping about
  40,000 pages a second, 2 to 2.5 times the rate of the runs beside it. Forced paging reproduces
  the difference. Four arenas are level with no limit there, within what 3 runs can tell; they
  were not run beside real swapping that heavy.
- **Forced paging** is `madvise(MADV_PAGEOUT)` on every anonymous mapping of the host, harsher than
  ordinary swapping.
- **Sound:** skipped hops are lost to the picture only. Buffers reaching the sink after their play
  time: none, except 1-2 in about 4,700 per run under forced paging, at every arena count. Not
  counted in the 30-drop run's session or in the 6 ordinary runs after it. Every run used
  `fakesink`, so a real device is not measured.
- **Opening a folder** restarts playback. For the first folder of a session, command to audio was
  about 61-77 ms in 6 runs without a limit and 60-151 ms in 12 with 2 or 4 arenas (estimated from
  the playback position). 3 of 6 runs were long with each limit and none without; the long ones
  also had 55-72 major page faults. Whether the limit causes this is not known.

## Beat tracking: Ballroom harness and a new tracker (2026-10-22)

`uv run python -m tools.beat_eval` streams all 698 Ballroom clips hop by hop through the real
Analyzer (9 s on 10 cores) and scores the beats (each `beatPhase` wrap while `bpm > 0`) with
mir_eval against the Krebs annotations. `tests/test_beat_eval_ballroom.py` holds these as a floor
when the dataset is present (`--fetch`, 1.5 GB to `~/.cache/tidalviz/ballroom`).

| Tracker | F | CMLt | AMLt | Acc1 | Acc2 |
| --- | --- | --- | --- | --- | --- |
| Old (ACF tempo + onset PLL), all 698 | 0.524 | 0.378 | 0.592 | 0.646 | 0.913 |
| ChaChaCha (best) | 0.717 | 0.696 | 0.908 | 0.991 | 0.991 |
| Quickstep (~200 BPM) | 0.485 | 0.001 | 0.720 | 0.000 | 1.000 |
| Waltz (3/4) | 0.284 | 0.119 | 0.235 | 0.309 | 0.700 |
| **New (beat score + comb tempo), all 698** | **0.661** | **0.522** | **0.688** | **0.726** | **0.950** |
| ChaChaCha | 0.763 | 0.751 | 0.813 | 1.000 | 1.000 |
| Quickstep | 0.534 | 0.000 | 0.754 | 0.000 | 1.000 |
| Waltz | 0.460 | 0.255 | 0.446 | 0.400 | 0.782 |

- **What moved the numbers** (half-set sweeps, then the full set): the cumulative beat score
  for phase (α 0.9, tightness 5, the paper's values; F 0.52 → 0.59); holding the tempo through
  weak estimates instead of dropping after ~1 s (+0.04 F; lock coverage was 82 %, Waltz 43 %);
  a comb over the ACF at 1–4 × the period with equal weights plus a ±16-frame moving-mean
  threshold on the envelope (Davies & Plumbley 2007; Acc1 0.64 → 0.73, Waltz and Jive most).
  Prior (120 BPM, ±1 octave) and range (60–180) were already best; a 220 ceiling trades CMLt
  for F, and a higher confidence bar costs far more than it saves. Analysis p99 78 µs.
- **`bpm` is now held until 1 s of silence** (a weak estimate never drops it). The old tracker
  also locked onto a made-up tempo (148–175 BPM) from silence; it no longer estimates while silent.
- **The old tracker had tempo mostly right up to an octave (Acc2 0.91); phase and continuity
  were the weak part (CMLt 0.38).** Quickstep (~200 BPM) sits above the 60–180 search range, so
  it still always halves (CMLt 0, AMLt fine); Waltz is still the weakest genre.
- **Libraries ruled out:** madmom (last PyPI release 2018, breaks on Python ≥ 3.10, models
  CC BY-NC-SA), BeatNet (needs madmom + PyTorch), BTrack/aubio (GPL) and essentia (AGPL) under
  our MIT license, librosa (offline only); `analysis/rhythm.py` implements the published
  algorithms instead (cumulative score: Stark, Davies & Plumbley, DAFx 2009).
- **Tie-Dye moves on the beat:** with a confident tempo an onset's surge is scaled to 0.2 and the
  dye swell follows the beat; before, an off-beat onset pushed the flow further than a beat
  (0.161 vs 0.129 unit radii).

## More reactive backgrounds: Tie-Dye, Skull Trip, Dark Sun, Eclipse, Marbling (2026-10-21)

Background motion = mean frame-to-frame pixel change over the background (subject excluded),
5–10 s deterministic windows in the harness; beat response = motion 150 ms after a strong onset
÷ 150 ms before. Each agent used its own meter, so compare rows, not visualizers.

| Visualizer | Loud ÷ silence (main → now) | Beat response (main → now) | What changed |
| --- | --- | --- | --- |
| Tie-Dye | 2.6 → 7.6 | 1.29 → 1.57 | new bands born per beat, coloured by the spectrum; auto pattern morphs every 32 beats |
| Skull Trip | 3.4 → 8.9 | 2.57 → 2.85 | stripes are contours of a distance field: closed loops born at beat-seeded emitters grow off screen |
| Dark Sun | 4.2 → 64.5 | 2.49 → 3.90 | flowing washes, beat-locked range drop and horizon shock, ground ripples; sun 2.4 → 32 |
| Eclipse | 1.3 → 19.6 (30.8 with water) | 1.01 → 1.45 | orbiting, re-forming clouds; water reflection (off/low/mid) |
| Marbling | ~3–9 → ~260 | 1.7–3.1 → 4.2 | every beat pours (by spectrum), currents between drops, tempo-locked combing |

- **Skull Trip is budget-limited on purpose:** every stripe motion shares one per-pixel alternation
  budget (≤ 3 Hz with Reduce flashing). On main the skull's nod/chomp moved every contour and spent
  most of it; the field now uses the skull's rest outline and the budget goes to the background.
- **Silence:** several visualizers now move *less* in silence than before, by design.
- **Harness:** each agent wrote its own motion meter; kept one built-in meter (`meter=1`, named
  zones) plus `motion_hook.py`; `silent=1` now zeroes levels in every audio mode.

## Blaze: flame-test materials and sparks (2026-10-15)

Eleven new palettes after the original four: propane, copper, boron, sodium, lithium, strontium,
potassium, calcium, barium (flame-test colours) and iron, nickel (sparks).

- **Blackbody rendering:** a material is `soot` × the blackbody glow plus `line` × `strength` × t^1.2
  (its emission lines/bands, filling the body more evenly than the soot), tone-mapped together.
  Propane is nearly soot-free, hence blue. Display gamma flattens colour ratios hard, so strontium
  and calcium need almost no green in their lines to read as red and brick orange.
  **Simple rendering:** a keyed ramp through a hand-picked `swatch`.
- **Iron and nickel barely tint a flame** (they burn like "natural"); they throw sparks:
  `lib/sparks.js`, a 1,024-slot structure-of-arrays pool (swap-remove, no per-frame allocation)
  spawned from the fuel line by rejection sampling on fuel, so sparks fly from the loud columns,
  at a rate set by the bass stoke and onset flare. Gravity + drag arcs; colour is blackbody cooling
  over life. Iron sparks fork into 3–5 short, hotter children (steel's carbon burst); nickel's are
  mixed 70% toward white and never fork. Drawn as soft additive streaks (35 ms of motion) after the
  composite. Spark motion runs on sim time, so Speed and reduce-motion slow it.
- Known gap: the spark pass's GPU cost isn't measured (worst case 1,024 streaks, a 172 KB
  `bufferSubData` per frame).

## Blaze: blackbody rendering (2026-10-15)

A new *Rendering* param: **blackbody** (default) or **simple** (the original hand-keyed ramps,
byte-identical stills).

- **Blackbody is Tetraballs' fire model, not a new one.** Heat t → K = 800 + 2400 · t^1.4, Planck's
  law at 610/550/465 nm, emission ∝ t^2.2, ACES tone map + display gamma. A test reads
  `shaders/tetraballs/volume.glsl` so the two can't drift. (Tetraballs' SIGGRAPH citations are its
  thin-film and sheen materials; the fire is plain Planck.)
- **Still a 256-texel LUT built on the CPU**, rebuilt on palette/rendering change: the GPU path and
  its cost are unchanged. `gain` (2) stands in for the density Tetraballs' ray march accumulates.
- **Palettes are re-tints of the blackbody fire:** blue gas and green chemical swap channels; ember
  mono is a deep-red → orange curve on luminance (the brightest channel saturates early and looked flat).
- The low-heat tips are less red than the old ramp (r/g ≈ 3.8 at t = 0.2, against 14): that is a
  ~1050 K blackbody after display gamma, so the red-tips test now asks r > 3.5 g.

## Performance pass (2026-10-11)

Fork only. Fewer machine resources at the same picture: each change is pixel-identical in the
render A/B (Playwright WebKit on Mesa llvmpipe, 2560×1440 stills, against the tree before the pass)
or moves at most 1/255 on a few pixels, as stated. Same Linux machine as above; "audit" marks an
estimate from the audit, not a measurement here.

**Host**
- **The control WebSocket declines permessage-deflate.** WebKitGTK offered it and aiohttp
  accepted, so every 29 KB frame was zlib-compressed in an executor thread (audit: ~2–3 points of
  host CPU, ~350–450 wakeups/s). Tests and `tools.cpu_budget` now make the same offer, at the real
  29,024-byte frame size.
- **Capture: `stdbuf -o0 pw-record --latency 512`.** `pw-record` writes with `fwrite()` to glibc's
  fully buffered stdout, which is why 512 delivered two blocks at once (above); at 256 every block
  arrived one 5.3 ms cycle late. Unbuffered, each cycle is one `write()`: half the graph rate forced
  on every client of the sink (187.5 → 93.75 Hz) and ~5.3 ms less audio-to-screen latency. Without
  `stdbuf`: 256 and one warning. Emulated with a ctypes `fwrite` writer, not measured live.
- **Digital silence.** A frame equal to the last one apart from `frameIndex`/`hostTime` goes out
  at most once a second (`KEEPALIVE_S`): 5 s of synthetic silence, 5 frames for 377 hops.
  `resume()` forces the next frame out, so a reloaded shell gets one. The analyzer skips window,
  FFT and sums once the window and the two before it are all zero (bit-identical; ~40 µs/hop at
  fft 2048, ~45–50 at 4096), and released bands below 1e-9 snap to 0 (exact zeros 6 s in, not
  2e-44 subnormals).
- **Analysis allocates nothing per hop** (~10 KB → ~1.1 KB transient; the tracemalloc bound goes
  from 16 KB to 2 KB). About −15 to −20 µs/hop paced; scalars move ≤ 3.8e-6 (summation order),
  bands and spectrum are bit-identical.
- `OPENBLAS_NUM_THREADS` defaults to 1 before numpy loads (`app.py`, `tools/`): 24 → 1 threads
  (audit: ~1.7 CPU-s per launch). dulwich and urllib3 load on the first git fetch:
  `tidalviz.plugins.git` import 25.5 → 3.8 ms (audit: ~6–7 MB RSS).
- Paused, the analysis thread sleeps on an Event: 48 → ≤ 2 voluntary switches over 40 blocks. The
  demo source renders its 8 s loop once: 78 → 4 µs per block (first loop bit-identical; after it the
  bass and pad partials restart their phase on the bar line).
- Dev-folder watcher step 10 → 50 ms, only while a dev folder is registered: idle wakeups ~100/s →
  20/s; save-to-callback p50 11 / max 19 ms → p50 50 / max 100 ms (budget 300).
- Static files carry ETag/Last-Modified and answer 304 (`FileResponse`). `/lib/three/<version>/`
  (now in the import map) and, outside `--dev`, `/sdk` are `immutable`; the rest `no-cache`; dev
  folders stay `no-store`.
- `pw-dump` runs off the loop, once per `hello` and `setSource`; the latest `setSource` wins. A
  saved `app:<pid>` source whose app has quit falls back to system audio with a warning. The hub
  carries a dropped frame's onset flag onto the frame that replaces it.
- `tools/thread_profile.py` (Linux): per-thread CPU and wakeups for tidalviz, its WebKit processes,
  Hyprland and PipeWire, plus main-thread UI runs/s (synthetic 60 Hz / 4 ms load: 60.0 runs/s,
  p50 4.01 ms). The HUD now says host CPU includes WebKit UI work.
- **Hyprland: a window on a hidden workspace stops rendering.** WebKitGTK never reports the page
  hidden there, so off screen it kept ~60 UI runs/s and the whole ~57 points of a core plus GPU.
  With the fix (Orbit High, synthetic:demo, one run, Firefox video on DP-1, no idle baseline):
  hidden 0 UI runs/s, system total 58.6 → 8.4 % of a core, WebProcess 15.9 → 0.3, GPU 59.6 W
  visible → 41.6 W hidden; a closed special workspace 6.1 %. Rendering resumes at once on show
  (59.8 runs/s), and DP-1's 30 Hz active workspace stays visible (31 runs/s).
  `tidalviz.hyprland` follows socket2 (only when
  `HYPRLAND_INSTANCE_SIGNATURE` is set; `TIDALVIZ_HYPRLAND_VISIBILITY=0` turns it off) and the host
  sends `windowVisibility`: the shell pauses plugins as for a hidden page, the host stops
  publishing, analysis keeps running. Workspaces are matched by `address` on Hyprland 0.57, which
  gives special and named ones no `id`, and by `id` on 0.56; an unknown shape counts as visible and
  logs one warning. Visible: a monitor's active or open special workspace,
  pinned, a screencast seen starting, our window not listed, any read failure. Gaps: overview
  plugins (hyprexpo) show a paused frame; group tabs, occlusion and DPMS-off still count as
  visible; a screencast started before launch is seen only when it next resumes after a 500 ms
  pause in its frames (Hyprland re-sends `screencast` per session then); under XWayland
  (`GDK_BACKEND=x11`) a window that moves itself to a shown workspace sends no event, so it stays
  paused until the next one. macOS is unchanged.

**Shell and SDK**
- **Throttle click: the shell decides.** Active iframe only, 15–35 fps and
  < 0.8 × min(60, `fpsCap`), sent as `perf.throttled`; the host clicks when `perf.clickable` is
  also true (nothing covers the window's centre), and on the shell's `unthrottle` as soon as a new
  iframe is ready (2026-12-23). WebKit holds a
  never-clicked iframe near 20 fps on macOS but ~30 on Linux (Playwright's WebKit: ~31), so the
  first band, 15–25, never clicked here. Battery's 30 fps cap or a 30 Hz monitor no longer takes the
  pointer; a plugin GPU-bound below 15 fps is deliberately not clicked.
- Hidden page: the 10 s ready timeout counts only while visible (fresh 10 s on return); auto-cycle
  stops. The GTK host sends the monitor's `refreshHz` (macOS: 0, unchanged); under 55 Hz the fps cap
  follows it. Auto/High send `maxDpr` 0 and the SDK re-sizes on a resolution change. Params go live
  on input and are saved on change.
- The HUD renders on data, not at 4 Hz; no devlog DOM outside dev mode; non-fatal plugin errors
  capped at 5/s per plugin; closed panels render on open; the pointer path allocates nothing.
- **`depth: false`** (manifest, webgl2/three, default true) on Stargate, Radar, Dark Sun, Eclipse,
  Marbling, Tetraballs, Cosmic Peanut and the template. Undertow, Blaze, Cascade, Tie-Dye, Skull
  Trip and Laminar keep the depth buffer: llvmpipe shades their final pass up to 1 LSB differently
  when the target has no depth attachment, even with the depth test off. VRAM saving not measured.

**Visualizers** (bit-identical unless a delta is given)
- Orbit, Tentacube: `OutputPass.needsSwap = false`, so the composer never allocates its second
  full-res HalfFloat target (~44 MB at 1440p); bloom off at Bloom 0; Orbit's ring in one pass and
  pillar matrices built once. Tentacube draws its background after the creature (early-Z).
- Blaze: RG16F/R16F sim targets on the half-float path and uniforms set once (238 → 148 GL
  calls/frame, by the commit). Cascade: R16F mist. Radar: one-channel phosphor (R16F, ~12.6 MB less
  traffic per frame and VRAM). Laminar: RG16F velocity, 262 → 199 calls/frame. Eclipse: 41 → 36.
  Cosmic Peanut: 37 → 24.
- ALU skipped where the result can't change: Eclipse corona trees and cloud mask, Marbling drag
  cull, Dark Sun range, Tie-Dye knot noise, Skull Trip jaw (exact `min()` bound) and the stripes
  under the opaque skull, Laminar's reflection outside the ball, Tetraballs' volume pass scissored
  to the sphere (proven by a float32 brute-force test). Bars and Marbling skip frames that would
  redraw the same image (Marbling: ~80% of frames in silence); `plugin-api.md` now says an undrawn
  frame keeps the last image, which the fps cap already relied on.
- Cosmic Peanut: Fine lines hold a 1×1 soft texture (−14.7 MB at DPR 1); plain Soft lines at 1:1
  draw straight to the canvas (no 14.7 MB texture, no copy); instanced `LINE_STRIP`s replace the
  vertex and index buffers (−1 to −1.6 MB). The README gives GPU memory per DPR.
- ≤ 1/255: Undertow's hue matrix on the CPU (≤ 0.006% of pixels), Stargate `pow` → multiplies
  (≤ 0.012%), Tie-Dye CPU absorbance (≤ 0.002%), Skull Trip CPU uniforms (≤ 0.014%), Eclipse and
  Marbling `pow` skips (≤ 6 px), Cosmic Peanut's removed varying (1–2 px in its group's render,
  bit-identical in the merged tree).
- **Tried and dropped (changed pixels):** Blaze analytic curl noise (the sim diverges, 7–21% of
  pixels); Undertow's atan-free swirl (1/255 on up to 0.73%); Tentacube's fold sign test (1–2
  mirror-line pixels per still); Pulsar's cached row paths (~128 AA edge pixels); Radar's decay
  clock (trails up to 5/255 brighter, cause not found); Skull Trip's teeth skip (up to 5/255); the
  MSAA → canvas resolve in Cosmic Peanut (no safe probe). three 0.186.1 ships no min build, so
  three.js stays unminified.

**Render A/B of the merged tree** (all 18 visualizers, drums and music, stills 30/90/150): Bars,
Orbit, Pulsar, Blaze, Cascade, Radar, Tentacube, Dark Sun, Tetraballs, Halo and Cosmic Peanut are
bit-identical; Laminar shares a bit-identical outcome on every still (RUNS=3). The rest move at
most 1/255: Undertow ≤ 0.006% of pixels, Stargate ≤ 0.012%, Tie-Dye ≤ 0.002%, Eclipse ≤ 6 px,
Marbling 1 px. Skull Trip ≤ 0.014%: a deterministic 1/255 shift (each tree is stable over 3 runs
and they share no outcome on 4 of 6 stills, ~500 px on two), so it is accepted, not bit-identical.

Known gap: no live per-process CPU/GPU measurement of the merged app yet; everything above is unit
tests, emulation and llvmpipe renders, not the RTX 4090 or macOS. Soft lines with antialias at
DPR 1 (Cosmic Peanut) is still ~44.7 MB, over the PRD's 10 MB.

## Linux support (2026-10-02)

**Machine (not the M4 Pro above):** Linux 7.2 (CachyOS), i9-12900KF, RTX 4090 (driver 615.71),
PipeWire 1.6, WebKitGTK 2.52, Hyprland 0.56 on Wayland, 2560×1440 @ 60 Hz.

**Capture** (`capture/pipewire_source.py`): `pw-record --raw` on a pipe, 512-frame blocks.
`--latency 256` gives one block per 10.7 ms; 512 delivers two at once (a dropped hop). Per-app pids
come from `application.process.id`, else `pipewire.sec.pid`. A per-app target is pinned with
`node.dont-reconnect`: otherwise WirePlumber re-links `pw-record` to the microphone when the app's
stream ends. The watchdog marks the source `failed` when `pw-record` delivers no data for 1 s (4 s
before the first block, for a sink waking from suspend); silent audio still streams zero blocks.

| Measure (pink noise via `speaker-test`) | Result | Budget / macOS note |
| --- | --- | --- |
| Block interval, 5 s | p1/p50/p99 10.61 / 10.67 / 10.72 ms | 10.67 ms ideal |
| Headless host CPU, 60 s, `tools.cpu_budget` | **2.4%** (analysis 1.4, main 0.6, reader 0.2) | < 10% (macOS 6.6%) |
| Orbit bench, fullscreen 2560×1440 | 58.5–59.5 fps, p99 33 ms, 0.9–2.9% dropped | 60 fps, p99 20 ms |
| Audio-to-screen p95 (same runs) | 31.4–31.7 ms | 50 ms |
| App with window, Orbit, 1440p (% of one core) | `tidalviz` **30–33%**, WebProcess 10% | **over the budget** (macOS 13.8%) |

- **Windowed host CPU is 30–33%, over the 10% budget, and not fixed here.** The GTK main thread is
  25% of it. `py-spy record --native` shows no Tidalviz Python on the hot path, only GTK/GDK and
  NVIDIA's EGL-Wayland libraries; what wakes it ~92 times a second isn't established.
- **Crash on NVIDIA + native Wayland, and the fix.** The app died ~1 s after launch (`Gdk-Message:
  Error 71 (Protocol error)`). One variable at a time, 12 s launches (exit 124 = survived):

  | Variant | Exit | Error 71 |
  | --- | --- | --- |
  | baseline | 1, dead in ~1 s | yes |
  | `WEBKIT_DISABLE_DMABUF_RENDERER=1` | 124 | 0 |
  | `__NV_DISABLE_EXPLICIT_SYNC=1` | 124 | 0 |
  | `GDK_BACKEND=x11` | 124 | 0 |

  `window_gtk.configure_gl_environment()` sets `__NV_DISABLE_EXPLICIT_SYNC=1` before GTK starts when
  `/proc/driver/nvidia/version` exists; a value the user set wins (`=0` brings the crash back).
- **Known gap: WebKitWebProcess segfaults on exit with the NVIDIA driver** (a core dump each
  time): `libwebkit2gtk` destructors call into `libnvidia-eglcore` after the window has gone. The
  app itself exits normally. Not fixed here.
- Not measured: switching the default output mid-stream, Flatpak apps.
- **Tried and dropped:** `WEBKIT_DISABLE_DMABUF_RENDERER=1` copies every frame through shared
  memory (Orbit 51.6 fps, WebKitWebProcess at 94.5% CPU, against 59.5 fps and 10.3% CPU with DMA-BUF
  kept); a Qt backend (WebEngine is Chromium, 524 MB); PyGObject as a default dependency (a bare
  `uv sync` would fail without headers), hence the `gtk` extra.

## Background and visual opacity (2026-10-02)

Two persisted settings, `backgroundOpacity` (0–1, default 0) and `visualOpacity` (0.1–1, default
1), live only while *Transparent background* is on.

- **Two sliders, and the visual's goes on a `.viz-layer` wrapper.** *Transparent background* only
  removes the black backdrop, but most visualizers paint nearly every pixel, so the window stays
  opaque. The backdrop alpha sits on the stage background. The visual opacity sits on a new
  `.viz-layer` around the plugin iframes, not on `.stage` (that would fade the backdrop too) and not
  on each iframe (the plugin host animates their inline `opacity` for the crossfade).
- **Fade live on `input`, save on `change`.** Each `settings` message rewrites settings.json.
- Visual stops at 0.1 so the visual can fade but never vanish; Background has no floor.

Unit and e2e tests pass on macOS (2026-10-14). Known gap: the GPU cost of the extra compositing
layer below opacity 1 is unmeasured.

## Visualizer batch: Tentacube, Tie-Dye, Skull Trip, Dark Sun, Eclipse, Marbling, Laminar, Tetraballs (2026-09-28)

Built in parallel worktrees and merged one at a time. GPU times were measured on the M4 Pro at
2560×1440 while up to seven agents were rendering, so treat them as rough upper bounds (the
reference M1 Air is roughly 3–4× slower).

| Visualizer | Technique | GPU (M4 Pro, loaded) |
| --- | --- | --- |
| Tentacube | three.js; verlet tentacle chains (CPU, ~0.05 ms); material morph; Poincaré-disk tiling | ≤ 2.2 ms |
| Tie-Dye | half-res dye pass + full-res weave composite | 1.6–1.9 ms |
| Skull Trip | raymarched SDF skull (half res) over AA op-art stripes | 2.0–2.2 ms |
| Dark Sun | quarter-res watercolour washes + full-res sun/horizon; mirrored spectrum range | ~0.9 ms |
| Eclipse | procedural branching corona trees (noise gave worms/specks); third-res clouds | ~2.3 ms |
| Marbling | Jaffer drop/tine displacement, baked feedback with a 48-event queue | 1.4–2 ms |
| Laminar | stable-fluids sim (MacCormack, obstacle, confinement in the wake cone) | 3–3.6 ms |
| Tetraballs | raymarched metaballs; 9 materials (thin-film, Charlie sheen, dispersion…) | chrome ≤ 2.5; fire 3.5–10; smoke 4–9 |

- **Fire/smoke in Tetraballs likely miss 60 fps on an M1 Air at medium quality**; the low
  quality setting and auto render scale reduce them. To verify on the reference machine.
- **Photosensitivity:** every visualizer routes global brightness swings through the flash
  limiter. Skull Trip's check counts 4 changes/s at a 2% luminance threshold but 0 at 5%; WCAG's
  general-flash threshold is ~10% opposing changes, so it isn't a flash by that definition.
- **Harness:** the melody signal produced NaNs before t = 0 (negative modulo) and the drums kick
  peaked at ~30 Hz; both fixed. Headless WebKit paints a transparent page's unstyled iframe
  white, so backdrop colour in harness screenshots isn't reliable.
- Merging: parallel agents each appended a manifest entry and a test; a conflict can split a
  function in two, so the manifest test file is rebuilt from both sides rather than
  "keep both".

## Host CPU (2026-09-27)

Measured with `uv run python -m tools.cpu_budget` (headless host, WebSocket client in a separate
process so its CPU isn't counted) and an in-process sampler for the app with its window.

| Setup | Host process CPU |
| --- | --- |
| Headless, live TIDAL, before this work | ~7–8.6% (the earlier "~15%" probe counted its in-process client) |
| Headless, live TIDAL, after | **6.6%** — analysis 2.8, main/asyncio 1.5, catap drain 1.3, catap worker 0.8 |
| App with window, live TIDAL, after | 13.8% |
| App with window, live TIDAL, before (old code) | 23.3% |

- **Our code meets the < 10% budget.** The remaining ~7 points in the app are WKWebView's UI
  process, which lives in the host process and handles WebKit's per-frame layer commits and IPC
  at 60 fps. Getting the combined number under 10% would mean running the host in a separate
  process from the window — not done; it would meet the budget's letter, not its intent.
- **catap drain pacing** (`capture/catap_drain.py`): catap 0.6 polls its native ring every 1 ms
  (~1,000 wakeups/s for ~94 chunks). A wrapper around the private
  `AudioRecorder._drain_native_recorder` sleeps until just before the next chunk is due. It's
  guarded (no method ⇒ warning, catap untouched) and catap is pinned `~=0.6.0` so an upgrade is a
  deliberate step. This was most of the window-app improvement.
- Analysis: fewer, fused numpy calls per hop; planar mirrored ring with a zero-copy view of the
  newest frames; float32 spectrum after the float64 FFT. Golden-value tests pinned the outputs
  first. Analysis p50 ≈ 0.20–0.23 ms live.
- Tried and dropped: a lock-as-doorbell instead of the ring's Condition — no measurable gain.

## Integration — app, bench, e2e (2026-09-26)

- **Plugins were stuck at 20 fps in the app.** The shell's iframes ignore the pointer (so the
  shell sees the mouse), so the native click that lifts WebKit's cross-origin rAF throttle never
  reached the plugin. Now, while the active plugin reports < 40 fps, its iframe accepts the
  pointer; the shell then takes keyboard focus back. The fix is occasionally flaky in the real
  window (one bench run stayed at 22 fps); the host re-clicks every 2 s.
- **No 120 Hz WebKit preference.** Turning off `PreferPageRenderingUpdatesNear60FPSEnabled` made
  WKWebView pace frames irregularly: Orbit 48 fps / 26% dropped vs 59.9 fps / 0.56% at the default.
- **Bench, Orbit, live TIDAL audio, 2560×1440 canvas (M4 Pro, window alone):** 59.9 fps, 0.7%
  dropped, frame p99 37 ms (budget 20), audio-to-screen p95 ~33–57 ms (budget 50), analysis p50
  0.19 ms, capture→send p95 0.7 ms, **host CPU ~20% (budget 10%)**. Two app windows at once push
  latency to ~500 ms — measure alone.
- **Host CPU breakdown (headless probe):** analysis thread ~7% (Analyzer 0.46–0.54 ms thread CPU
  per hop live vs 44 µs in a hot loop: per-call numpy overhead on cold caches; `AnalysisContext.load`
  alone is 0.18 ms), catap capture workers ~6%, event loop ~2%. QoS user-interactive doesn't help.
  Reaching 10% needs far fewer numpy calls per hop (batching extractors) — open decision.
- **Frame contract:** waveform is now 2,048 samples per channel (Cosmic Peanut): mono 12,640 B,
  stereo 29,024 B.

## M1/M2 components — parallel lanes (2026-09-25)

Built in parallel worktrees (audio, host, plugins, sdk, shell, viz, spike) against the M0
contracts, then merged. The app entry point that wires them together is the next step.

**M1 spike: WKWebView (tools/spike/REPORT.md).** The architecture holds, with two changes:
- WebKit throttles rAF in a cross-origin iframe to **20 Hz until the user interacts with it**
  (no preference turns this off). One synthetic NSEvent click into the window after each plugin
  is ready lifts it. Host send → first iframe rAF: 47 ms p95 without, **17 ms p95 at 60 Hz and
  9 ms at 120 Hz** with it. Estimated audio-to-screen ≈ 33–49 ms, inside the 50 ms budget.
- The plugin iframe **shares the shell's WebContent process and main thread**: `while(true){}`
  freezes the shell. Heartbeat detection works; recovery needs
  `_killWebContentProcessAndResetState()` + `reload()` (plain reload does nothing).
- WebGL2 and WebGPU both work in the sandboxed iframe. rAF is 60 Hz on ProMotion unless
  `PreferPageRenderingUpdatesNear60FPSEnabled` is turned off. `performance.now()` has 1 ms
  resolution in WKWebView. On-top windows ignore the first fullscreen toggle.
- Site isolation (private `SiteIsolationEnabled` + plugin served from `localhost`) gives the
  plugin its own process so a hang doesn't freeze the shell — an M2 experiment, flag is unstable.

**Audio.** Analysis p50 44 µs / p99 124 µs in the benchmark; live on the real pipeline with TIDAL
p50 ≈ 0.5 ms, p99 0.77–0.91 ms (cores idle down between hops; the analysis thread uses Mach
real-time scheduling, without it p99 ≈ 1.8 ms). Capture → publish p95 0.9 ms. Zero per-frame
allocation (tracemalloc test). Onsets: every click detected once, 0.67 ms error. Tempo locks in
2.9 s at 120 ± 0.2 BPM. Reserved scalar 13 is now **`onsetAge`** (sub-hop onset timing).
Known gap: tempo can land an octave off on ambiguous material.

**Host.** Loopback p95 0.5 ms for 10.6 KB frames at 94 Hz, 100% delivered. The bootstrap page's
CSP carries a per-response nonce (the §3 CSP as first written blocked its own inline scripts —
the spike found the same). Paths reject hidden segments; dev harnesses and `*.test.js` are not
served.

**Plugins.** Dev-folder save → callback ≈ 30 ms. Real HTTPS fetch of a small GitHub repo ≈ 5.5 s.
Keys: built-ins use their folder name, dev folders `dev-<slug>-<hash8>`.

**SDK / shell.** SDK overhead is below WKWebView's 1 ms timer (µs-level in micro-benchmarks);
shell forwarding ≈ 3–20 µs per frame. Frames are forwarded by transfer.

**Viz.** At 2560×1440 in WebKit: Bars 0.1/0.2 ms, Undertow ≤0.05/0.1 ms (+~0.7 ms GPU), Orbit
0.1/0.5 ms (+~0.8 ms GPU), Template ≤0.05/0.1 ms CPU p50/p99. Vendored three 0.186.1 is 6.6 MB.

## M0 — contracts (2026-09-25)

- **Frame v1 channels are planar** (mono, left, right) instead of interleaved, so every waveform
  view is zero-copy. Mono 6,496 B, stereo 10,592 B. See docs/protocols.md §1.
- **Shell and SDK are plain ES modules with JSDoc types**, type-checked by `tsc --checkJs`. The PRD
  asks for TypeScript built at build time *and* a checkout that runs with only uv; shipping source
  that needs no build satisfies both, with no committed build output to drift. Node is dev-only.
- **aiohttp serves HTTP and the WebSocket** on one event loop (the PRD allowed aiohttp for HTTP and
  named `websockets` for WS); one dependency instead of two.
- **Manifest `fallback`** is the `id` of another entry in the same manifest.
- **catap live check:** system capture delivers 48 kHz stereo float32, 512-frame buffers
  (~94 callbacks/s) with real signal from TIDAL — the hop matches catap's buffer size.
