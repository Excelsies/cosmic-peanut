// The shell controller: owns UI state, reacts to host messages and plugin events, and builds
// the player UI. Everything with side effects is injected so it runs under happy-dom.

import { h } from "./dom.js";
import { createHud } from "./hud.js";
import { createIdle } from "./idle.js";
import { keyAction } from "./keys.js";
import { renderLibrary } from "./library.js";
import { renderParams, resolveValues } from "./params.js";
import { createPlayer } from "./player.js";
import { createPluginHost, formatError } from "./pluginHost.js";
import { qualityProfile } from "./quality.js";
import { VISUAL_OPACITY_MIN } from "./validate.js";

/**
 * @typedef {import("./validate.js").HostMessage} HostMessage
 * @typedef {import("./validate.js").VizInfo} VizInfo
 * @typedef {import("./validate.js").RepoInfo} RepoInfo
 * @typedef {import("./validate.js").SourceInfo} SourceInfo
 * @typedef {import("./validate.js").Settings} Settings
 * @typedef {import("./validate.js").ParamValues} ParamValues
 * @typedef {import("./validate.js").QualityMode} QualityMode
 * @typedef {import("./pluginHost.js").PluginEvent} PluginEvent
 * @typedef {ReturnType<typeof createPluginHost>} PluginHost
 * @typedef {"library" | "params" | "settings" | "queue"} PanelName
 *
 * @typedef {object} AppDeps
 * @property {HTMLElement} root
 * @property {(msg: object) => boolean} send
 * @property {(deps: import("./pluginHost.js").PluginHostDeps) => PluginHost} [createPluginHost]
 */

const IDLE_MS = 3000;
const LOG_LINES = 200;
// A plugin failing every other frame never reaches the SDK's 3-in-a-row fatal limit.
const ERRORS_PER_S = 5;
const AUTO_CYCLE_CHOICES = [0, 15, 30, 60, 120, 300];
const UNLOAD_HIDDEN_CHOICES = [0, 60, 300, 900, 1800, 3600];
const QUALITY_LABELS = /** @type {const} */ ([
  ["auto", "Auto"],
  ["high", "High"],
  ["balanced", "Balanced"],
  ["battery", "Battery"],
]);
const CONNECTING = "Connecting to Tidalviz…";

/** @param {number} s */
const cycleLabel = (s) => (s === 0 ? "Off" : s < 60 ? `Every ${s} s` : `Every ${s / 60} min`);

/** @param {number} s */
const unloadLabel = (s) => {
  if (s === 0) return "Off";
  if (s % 3600 === 0) return `After ${s / 3600} hour${s === 3600 ? "" : "s"}`;
  return s % 60 === 0 ? `After ${s / 60} min` : `After ${s} s`;
};

/** @param {AppDeps} deps */
export function createApp(deps) {
  const { root, send } = deps;
  const doc = root.ownerDocument;

  // ---- state -------------------------------------------------------------------------------
  /** @type {VizInfo[]} */ let visualizers = [];
  /** @type {RepoInfo[]} */ let repos = [];
  /** @type {SourceInfo[]} */ let sources = [];
  /** @type {string | null} */ let activeSource = null;
  /** @type {Map<string, { commit: string; message: string }>} */ const updates = new Map();
  /** @type {Map<string, ParamValues>} */ const values = new Map();
  /** @type {string | null} */ let selected = null;
  /** @type {string[]} */ const history = [];
  /** @type {Required<Pick<Settings, "quality" | "reduceFlashing" | "autoCycleSeconds" | "unloadHiddenSeconds" | "hudVisible" | "transparent" | "backgroundOpacity" | "visualOpacity">>} */
  const settings = {
    quality: "auto", reduceFlashing: true, autoCycleSeconds: 0, unloadHiddenSeconds: 300, hudVisible: false, transparent: false,
    backgroundOpacity: 0, visualOpacity: 1,
  };
  // Transparent: no backdrop, so the desktop shows behind the (alpha) plugin canvas.
  const applyTransparent = () => root.classList.toggle("transparent", settings.transparent);
  // Both sliders apply in transparent mode only; off, the saved values are ignored.
  const applyOpacity = () => {
    root.style.setProperty("--bg-alpha", String(settings.backgroundOpacity));
    root.style.setProperty("--visual-opacity", String(settings.transparent ? settings.visualOpacity : 1));
  };
  let dev = false;
  let hostUnloads = false; // the host ends this web process itself when hidden (Linux)
  let keepLoaded = false; // the host allows no unloading in this run (--dev, benchmarks)
  let refreshHz = 0; // the window's monitor; 0 = unknown
  let scale = 0; // its true scale; 0 = unknown
  let overlaysHidden = false;
  /** @type {PanelName | null} */ let openPanel = null;
  /** @type {Element | null} */ let returnFocus = null;
  /** @type {string | null} */ let installId = null;
  /** @type {ReturnType<typeof setInterval> | undefined} */ let cycleTimer;
  // The host's view of the window (`windowVisibility`): on Hyprland the page is never "hidden"
  // even when its workspace isn't shown. Visible means both the page and the host say so.
  let hostVisible = true;
  const visible = () => hostVisible && doc.visibilityState !== "hidden";
  /** When the window went out of sight (`Date.now()`). @type {number | null} */
  let hiddenSince = null;
  /** @type {ReturnType<typeof setTimeout> | undefined} */ let unloadTimer;
  /** Hidden long enough that no visualizer is loaded; `selected` says what loads on show. */
  let unloaded = false;
  let connectionMessage = false;
  /** Visualizer whose error the overlay shows. @type {string | null} */ let errorKey = null;

  // ---- DOM -----------------------------------------------------------------------------------
  const vizLayer = h("div", { class: "viz-layer" });
  const stage = h("div", { id: "stage", class: "stage" }, vizLayer);
  const empty = h("div", { class: "empty", hidden: true });
  const nowName = h("span", { class: "now-name" }, "");
  const nowRepo = h("span", { class: "now-repo" }, "");
  const sourceSel = /** @type {HTMLSelectElement} */ (h("select", { id: "source", "aria-label": "Audio source" }));
  /** @param {string} label @param {string} key @param {() => void} fn @param {string} [cls] */
  const btn = (label, key, fn, cls = "icon-btn") =>
    h("button", { type: "button", class: cls, title: key ? `${label} (${key})` : label, onclick: fn }, label);

  const libraryBody = h("div", { class: "panel-body" });
  const paramsBody = h("div", { class: "panel-body" });
  const settingsBody = h("div", { class: "panel-body" });
  const player = createPlayer({ root, bar: () => bottombar, send, toggleQueue: () => togglePanel("queue"), closePanels: () => closePanels(), visible });
  /** @param {PanelName} name @param {string} title @param {HTMLElement} body @param {string} cls */
  const panel = (name, title, body, cls) =>
    h(
      "section",
      { id: name, class: `panel overlay ${cls}`, role: "dialog", "aria-label": title, hidden: true },
      h(
        "header",
        { class: "panel-head" },
        h("h2", {}, title),
        h("button", { type: "button", class: "close", "aria-label": `Close ${title}`, onclick: () => closePanels() }, "✕"),
      ),
      body,
    );
  const panels = {
    library: panel("library", "Library", libraryBody, "sheet"),
    params: panel("params", "Parameters", paramsBody, "drawer"),
    settings: panel("settings", "Settings", settingsBody, "drawer"),
    queue: panel("queue", "Queue", player.queueBody, "drawer"),
  };

  const hudEl = h("div", { id: "hud", class: "hud", "aria-label": "Performance" });
  const hud = createHud(hudEl);
  const status = h("p", { id: "status", class: "status", role: "status", "aria-live": "polite" });
  const errorText = h("p", { class: "error-text" });
  const errorBox = h(
    "div",
    { id: "error", class: "toast toast-error", role: "alert", hidden: true },
    h("strong", {}, "Visualizer error"),
    errorText,
    h("button", { type: "button", onclick: () => (errorBox.hidden = true) }, "Dismiss"),
  );
  const permission = h(
    "div",
    { id: "permission", class: "toast", hidden: true },
    h("p", {}, "No sound is coming through — Tidalviz may need permission to capture audio."),
    h("button", { type: "button", class: "primary", onclick: () => send({ type: "openPermissions" }) }, "Open System Settings"),
  );
  const devlog = h("pre", { id: "devlog", class: "devlog", hidden: true, "aria-label": "Plugin console" });

  const noticeOk = h("button", { type: "button", class: "primary", onclick: () => dismissNotice() }, "Got it");
  const notice = h(
    "div",
    { id: "notice", class: "modal", role: "dialog", "aria-modal": "true", "aria-labelledby": "notice-title", hidden: true },
    h(
      "div",
      { class: "modal-card" },
      h("h2", { id: "notice-title" }, "Photosensitivity notice"),
      h(
        "p",
        {},
        "Some visualizers show flashing lights and fast-moving patterns that may trigger seizures in people with photosensitive epilepsy. ",
        "“Reduce flashing” is on, which limits full-screen brightness changes to three per second. You can change it in Settings.",
      ),
      h("div", { class: "modal-actions" }, noticeOk),
    ),
  );

  const installBody = h("div", {});
  const installOk = h("button", { type: "button", class: "primary", onclick: () => answerInstall(true) }, "Install");
  const install = h(
    "div",
    { id: "install", class: "modal", role: "dialog", "aria-modal": "true", "aria-labelledby": "install-title", hidden: true },
    h(
      "div",
      { class: "modal-card" },
      h("h2", { id: "install-title" }, "Install visualizers?"),
      installBody,
      h(
        "p",
        { class: "muted" },
        "Visualizers run in a sandbox: they can't access your files, the network, or other apps. They only receive audio analysis data.",
      ),
      h(
        "div",
        { class: "modal-actions" },
        h("button", { type: "button", class: "cancel", onclick: () => answerInstall(false) }, "Cancel"),
        installOk,
      ),
    ),
  );

  const topbar = h(
    "header",
    // pywebview drags the frameless window from elements with this class.
    { class: "topbar overlay pywebview-drag-region" },
    h("div", { class: "now" }, nowName, nowRepo),
    h(
      "div",
      { class: "controls" },
      h("label", { class: "source" }, h("span", { class: "sr-only" }, "Source"), sourceSel),
      btn("Library", "L", () => togglePanel("library")),
      btn("Parameters", "", () => togglePanel("params")),
      btn("Settings", "", () => togglePanel("settings")),
    ),
  );
  const bottombar = h(
    "footer",
    { class: "bottombar overlay" },
    h(
      "div",
      { class: "transport" },
      btn("Previous", "Shift+N", () => step(-1)),
      btn("Next", "N", () => step(1)),
    ),
    status,
    h(
      "div",
      { class: "transport" },
      btn("HUD", "P", () => toggleHud()),
      btn("Full screen", "F", () => send({ type: "window", action: "fullscreen" })),
    ),
  );

  root.classList.add("shell");
  root.replaceChildren(
    stage,
    empty,
    hudEl,
    topbar,
    bottombar,
    panels.library,
    panels.params,
    panels.settings,
    panels.queue,
    h("div", { class: "toasts overlay-keep" }, errorBox, permission),
    devlog,
    notice,
    install,
  );

  // ---- plugin host ---------------------------------------------------------------------------
  const pluginHost = (deps.createPluginHost ?? createPluginHost)({
    container: vizLayer,
    settings: { quality: settings.quality, reduceFlashing: settings.reduceFlashing, ...qualityProfile(settings.quality, refreshHz, scale) },
    visible,
    onEvent,
  });

  // ---- pointer input: drags on the stage go to the active plugin -----------------------------
  /** @type {{ id: number, x: number, y: number } | null} */
  let drag = null;
  /** @param {PointerEvent} e @param {"down" | "move" | "up"} kind */
  const forward = (e, kind) => {
    const r = stage.getBoundingClientRect();
    const x = e.clientX - r.left, y = e.clientY - r.top;
    const dx = kind === "move" && drag ? x - drag.x : 0, dy = kind === "move" && drag ? y - drag.y : 0;
    if (drag) (drag.x = x), (drag.y = y);
    pluginHost.pointer(kind, x, y, dx, dy);
  };
  stage.addEventListener("pointerdown", (e) => {
    drag = { id: e.pointerId, x: 0, y: 0 };
    stage.setPointerCapture?.(e.pointerId);
    forward(e, "down");
  });
  stage.addEventListener("pointermove", (e) => {
    if (drag && e.pointerId === drag.id) forward(e, "move");
  });
  for (const type of ["pointerup", "pointercancel"]) {
    stage.addEventListener(type, (e) => {
      const pe = /** @type {PointerEvent} */ (e);
      if (!drag || pe.pointerId !== drag.id) return;
      forward(pe, "up");
      drag = null;
    });
  }

  // ---- helpers -------------------------------------------------------------------------------
  /** @param {string} key */
  const find = (key) => visualizers.find((v) => v.key === key);
  const enabled = () => visualizers.filter((v) => !v.disabled);
  /** @param {VizInfo} v */
  const valuesFor = (v) => resolveValues(v.params, values.get(v.key) ?? v.values);

  /** @param {"info" | "warn" | "error"} level @param {string} text */
  function setStatus(level, text) {
    status.textContent = text;
    status.dataset.level = level;
    connectionMessage = false;
  }

  /** Outside dev mode the console is never shown: lines stay strings until it is. @type {string[]} */
  const logLines = [];
  /** Per plugin, so a chatty one can't hide another's errors. @type {Map<string, { at: number, shown: number, dropped: number }>} */
  const errorBudgets = new Map();

  /** @param {string} line */
  function log(line) {
    if (!dev) {
      if (logLines.push(line) > LOG_LINES) logLines.shift();
      return;
    }
    devlog.append(line + "\n");
    while (devlog.childNodes.length > LOG_LINES) devlog.firstChild?.remove();
    devlog.scrollTop = devlog.scrollHeight;
    if (dev) devlog.hidden = false;
  }

  function renderNow() {
    const v = selected ? find(selected) : undefined;
    nowName.textContent = v ? v.name : "";
    nowRepo.textContent = v ? v.repo : "";
    empty.hidden = visualizers.length > 0;
    if (!empty.hidden) {
      empty.replaceChildren(
        h("h1", {}, "No visualizers yet"),
        h("p", {}, "Add visualizers from a git URL or a local folder."),
        h("button", { type: "button", class: "primary", onclick: () => togglePanel("library") }, "Open Library"),
      );
    }
  }

  // Closed panels aren't rebuilt (each switch would rebuild every card); they render on open.
  let libStale = true;
  let paramsStale = true;

  function renderLib() {
    libStale = openPanel !== "library";
    if (libStale) return;
    renderLibrary(libraryBody, { visualizers, repos, active: selected, updates }, {
      select: (key) => {
        select(key);
        closePanels();
      },
      enable: (key) => send({ type: "enable", key }),
      install: (url) => {
        send({ type: "install", url });
        setStatus("info", "Fetching visualizers…");
      },
      addFolder: () => send({ type: "addFolder" }),
      update: (repo) => send({ type: "update", repo }),
      rollback: (repo) => send({ type: "rollback", repo }),
      remove: (repo) => send({ type: "remove", repo }),
    });
  }

  function renderParamsPanel() {
    paramsStale = openPanel !== "params";
    if (paramsStale) return;
    const v = selected ? find(selected) : undefined;
    if (!v) {
      paramsBody.replaceChildren(h("p", { class: "muted" }, "No visualizer selected."));
      return;
    }
    // Live to the plugin on input, saved on change: each params message rewrites the file.
    renderParams(
      paramsBody,
      v.params,
      valuesFor(v),
      (all, changed) => {
        values.set(v.key, all);
        if (pluginHost.activeKey === v.key || pluginHost.pendingKey === v.key) pluginHost.setParams(changed);
      },
      (all) => send({ type: "params", key: v.key, values: all }),
    );
  }

  function renderSources() {
    sourceSel.replaceChildren(...sources.map((s) => h("option", { value: s.id }, s.name)));
    if (activeSource) sourceSel.value = activeSource;
  }

  /** @param {string} id @param {string} label @param {HTMLElement} control */
  const field = (id, label, control) => h("div", { class: "field" }, h("label", { for: id }, label), control);

  /** A select over a number of seconds; a saved value that isn't a choice gets its own option.
   * @param {string} id @param {number[]} choices @param {(s: number) => string} label
   * @param {"autoCycleSeconds" | "unloadHiddenSeconds"} key @param {() => void} apply */
  function secondsSelect(id, choices, label, key, apply) {
    const all = choices.includes(settings[key]) ? choices : [...choices, settings[key]];
    const el = /** @type {HTMLSelectElement} */ (
      h("select", { id }, all.map((s) => h("option", { value: String(s) }, label(s))))
    );
    el.value = String(settings[key]);
    el.addEventListener("change", () => {
      settings[key] = Number(el.value);
      send({ type: "settings", [key]: settings[key] });
      apply();
    });
    return el;
  }

  function renderSettings() {
    const quality = /** @type {HTMLSelectElement} */ (
      h("select", { id: "quality" }, QUALITY_LABELS.map(([v, l]) => h("option", { value: v }, l)))
    );
    quality.value = settings.quality;
    quality.addEventListener("change", () => setQuality(/** @type {QualityMode} */ (quality.value)));
    const reduce = /** @type {HTMLInputElement} */ (h("input", { id: "reduce-flashing", type: "checkbox", checked: settings.reduceFlashing }));
    reduce.addEventListener("change", () => {
      settings.reduceFlashing = reduce.checked;
      send({ type: "settings", reduceFlashing: reduce.checked });
      pluginHost.setSettings({ reduceFlashing: reduce.checked });
    });
    const transparent = /** @type {HTMLInputElement} */ (h("input", { id: "transparent", type: "checkbox", checked: settings.transparent }));
    transparent.addEventListener("change", () => {
      settings.transparent = transparent.checked;
      applyTransparent();
      applyOpacity();
      backgroundOpacity.disabled = visualOpacity.disabled = !settings.transparent;
      send({ type: "settings", transparent: transparent.checked });
    });
    // Live on input, saved on change: each settings message rewrites the file.
    /** @param {string} id @param {number} min @param {"backgroundOpacity" | "visualOpacity"} key */
    const opacitySlider = (id, min, key) => {
      const input = /** @type {HTMLInputElement} */ (
        h("input", { id, type: "range", min: String(min), max: "1", step: "0.01", value: String(settings[key]), disabled: !settings.transparent })
      );
      input.addEventListener("input", () => {
        settings[key] = Math.min(1, Math.max(min, Number(input.value)));
        applyOpacity();
      });
      input.addEventListener("change", () => send({ type: "settings", [key]: settings[key] }));
      return input;
    };
    const backgroundOpacity = opacitySlider("background-opacity", 0, "backgroundOpacity");
    const visualOpacity = opacitySlider("visual-opacity", VISUAL_OPACITY_MIN, "visualOpacity");
    const cycle = secondsSelect("auto-cycle", AUTO_CYCLE_CHOICES, cycleLabel, "autoCycleSeconds", armCycle);
    const unloadHidden = secondsSelect("unload-hidden", UNLOAD_HIDDEN_CHOICES, unloadLabel, "unloadHiddenSeconds", armUnload);
    settingsBody.replaceChildren(
      field("quality", "Quality", quality),
      h("p", { class: "hint muted" }, "Balanced caps resolution at 1.5×; Battery at 1× and 30 fps."),
      h("div", { class: "field field-inline" }, h("label", { for: "reduce-flashing" }, "Reduce flashing"), reduce),
      h("div", { class: "field field-inline" }, h("label", { for: "transparent" }, "Transparent background"), transparent),
      field("background-opacity", "Background opacity", backgroundOpacity),
      field("visual-opacity", "Visual opacity", visualOpacity),
      field("auto-cycle", "Auto-cycle", cycle),
      field("unload-hidden", "Free memory when hidden", unloadHidden),
      h(
        "p",
        { class: "hint muted" },
        "Unloads the visualizer once the window has been out of sight this long. It starts over when you return; music keeps playing.",
      ),
      h("h3", { class: "section-title" }, "Window"),
      h(
        "div",
        { class: "button-row" },
        btn("Float on top", "T", () => send({ type: "window", action: "floatOnTop" }), "chip"),
        btn("Borderless", "", () => send({ type: "window", action: "borderless" }), "chip"),
        btn("Full screen", "F", () => send({ type: "window", action: "fullscreen" }), "chip"),
      ),
    );
  }

  /** @param {QualityMode} q */
  function setQuality(q) {
    settings.quality = q;
    send({ type: "settings", quality: q });
    pluginHost.setSettings({ quality: q, ...qualityProfile(q, refreshHz, scale) });
  }

  /** Not while hidden: a hidden visualizer never gets ready, so each step would fail. */
  function armCycle() {
    clearInterval(cycleTimer);
    cycleTimer = undefined;
    if (settings.autoCycleSeconds > 0 && visible()) {
      cycleTimer = setInterval(() => step(1), settings.autoCycleSeconds * 1000);
    }
  }

  // ---- unload while hidden -------------------------------------------------------------------
  /** The only way the selection gets on the stage: not while unloaded. */
  function mount() {
    const v = selected ? find(selected) : undefined;
    if (v && !unloaded) pluginHost.show(v, valuesFor(v));
  }

  /** Drop every plugin frame, to free their memory. Selection and settings stay. */
  function unload() {
    if (visible()) return; // shown, and the event is still on its way
    if (!install.hidden) return; // the prompt is being read; answering it arms again
    unloaded = true;
    pluginHost.dispose();
  }

  /** Follows visibility and the setting: one timer while hidden, a load on show. */
  function armUnload() {
    clearTimeout(unloadTimer);
    if (visible()) {
      hiddenSince = null;
      if (!unloaded) return;
      unloaded = false;
      mount();
      return;
    }
    hiddenSince ??= Date.now();
    if (hostUnloads || keepLoaded) return;
    const s = settings.unloadHiddenSeconds;
    if (!unloaded && s > 0) unloadTimer = setTimeout(unload, Math.max(0, hiddenSince + s * 1000 - Date.now()));
  }

  // ---- selection -----------------------------------------------------------------------------
  /** @param {string} key @param {{ persist?: boolean }} [opts] */
  function select(key, opts = {}) {
    const v = find(key);
    if (!v || v.disabled) return;
    if (key !== selected) {
      if (selected) {
        const i = history.indexOf(selected);
        if (i >= 0) history.splice(i, 1);
        history.push(selected);
      }
      selected = key;
      mount();
      renderNow();
      renderLib();
      renderParamsPanel();
    }
    if (opts.persist !== false) send({ type: "select", key });
  }

  /** @param {number} dir */
  function step(dir) {
    const list = enabled();
    if (list.length === 0) return;
    const i = list.findIndex((v) => v.key === selected);
    const next = list[(i + dir + list.length) % list.length];
    select(next.key);
    armCycle(); // manual steps restart the cycle clock
  }

  /** Pick something to show after `failed` went away. @param {string | null} failed */
  function fallback(failed) {
    for (let i = history.length - 1; i >= 0; i--) {
      const v = find(history[i]);
      history.splice(i, 1);
      if (v && !v.disabled && v.key !== failed) {
        selected = null;
        select(v.key);
        return;
      }
    }
    const first = enabled().find((v) => v.key !== failed);
    selected = null;
    if (first) select(first.key);
    else {
      renderNow();
      renderLib();
      renderParamsPanel();
    }
  }

  /** @param {string} key */
  function errorAllowed(key) {
    let b = errorBudgets.get(key);
    if (!b) errorBudgets.set(key, (b = { at: -Infinity, shown: 0, dropped: 0 }));
    const now = Date.now();
    if (now - b.at >= 1000) {
      if (b.dropped > 0) log(`${b.dropped} more errors from ${key} not shown`);
      b.at = now;
      b.shown = b.dropped = 0;
    }
    if (b.shown < ERRORS_PER_S) {
      b.shown++;
      return true;
    }
    b.dropped++;
    return false;
  }

  // ---- plugin events -------------------------------------------------------------------------
  /** @param {PluginEvent} e */
  function onEvent(e) {
    switch (e.kind) {
      case "ready":
        if (e.key === errorKey) errorBox.hidden = true; // e.g. a hot reload fixed it
        break;
      case "error":
      case "fatal": {
        if (e.kind === "error" && !errorAllowed(e.key)) break;
        const { type: _t, ...err } = e.error;
        send({ type: "pluginError", key: e.key, ...err });
        const name = find(e.key)?.name ?? e.key;
        errorText.textContent = `${name} — ${formatError(e.error)}`;
        errorBox.hidden = false;
        errorKey = e.key;
        log(`[${e.key}] ${formatError(e.error)}`);
        if (e.kind === "fatal") {
          if (e.wasActive) fallback(e.key);
          else {
            selected = pluginHost.activeKey;
            if (selected) send({ type: "select", key: selected });
            renderNow();
            renderLib();
            renderParamsPanel();
          }
        }
        break;
      }
      case "perf": {
        // A throttled one is about to be clicked: its pointer stays on until then.
        if (!e.throttled) takeBackFocus();
        const shell = pluginHost.shellStats();
        hud.setPerf(e.perf);
        hud.setShellMs(shell.p50);
        const p = e.perf;
        send({
          type: "perf",
          key: e.key,
          fps: p.fps,
          frameMsP50: p.frameMsP50,
          frameMsP99: p.frameMsP99,
          pluginMsP50: p.pluginMsP50,
          shellMs: shell.p50,
          renderScale: p.renderScale,
          dropped: p.dropped,
          throttled: e.throttled,
          clickable: e.clickable,
        });
        break;
      }
      case "unthrottle":
        send({ type: "unthrottle", key: e.key });
        break;
      case "clickEnded":
        takeBackFocus();
        break;
      case "onsetSeen":
        send({ type: "onsetSeen", frameIndex: e.frameIndex });
        break;
      case "log":
        log(`[${e.key}] ${e.text}`);
        break;
      case "contextLost":
        log(`[${e.key}] graphics context lost; restarting`);
        break;
    }
  }

  // ---- panels, dialogs, keys -----------------------------------------------------------------
  const modalOpen = () => !notice.hidden || !install.hidden;

  /** @param {PanelName} name */
  function togglePanel(name) {
    if (openPanel === name) {
      closePanels();
      return;
    }
    if (!openPanel) returnFocus = doc.activeElement;
    for (const [n, el] of Object.entries(panels)) el.hidden = n !== name;
    openPanel = name;
    if (name === "library" && libStale) renderLib();
    if (name === "params" && paramsStale) renderParamsPanel();
    if (name === "queue") player.renderQueue();
    root.classList.add("panel-open");
    idle.poke();
    const target = /** @type {HTMLElement | null} */ (panels[name].querySelector("input, select, button:not(.close)") ?? panels[name].querySelector("button"));
    target?.focus();
  }

  function closePanels() {
    const focused = doc.activeElement;
    if (focused instanceof HTMLElement && focused.closest(".panel")) focused.blur();
    for (const el of Object.values(panels)) el.hidden = true;
    if (openPanel && returnFocus instanceof HTMLElement && returnFocus.isConnected) returnFocus.focus();
    openPanel = null;
    returnFocus = null;
    root.classList.remove("panel-open");
  }

  function dismissNotice() {
    notice.hidden = true;
    send({ type: "settings", photosensitivityNoticeSeen: true });
  }

  /** @param {boolean} accept */
  function answerInstall(accept) {
    if (installId === null) return;
    send({ type: "installConfirm", id: installId, accept });
    installId = null;
    install.hidden = true;
    armUnload();
  }

  function toggleHud() {
    settings.hudVisible = !hud.visible;
    hud.setVisible(settings.hudVisible);
    send({ type: "settings", hudVisible: settings.hudVisible });
  }

  function applyOverlayClasses() {
    root.classList.toggle("overlays-hidden", overlaysHidden);
    player.sync();
  }

  /** @param {KeyboardEvent} ev */
  function onKey(ev) {
    const action = keyAction(ev);
    if (!action) return;
    if (action === "escape") {
      if (!install.hidden) answerInstall(false);
      else if (!notice.hidden) dismissNotice();
      else if (openPanel) closePanels();
      else if (overlaysHidden) {
        overlaysHidden = false;
        applyOverlayClasses();
      } else return;
      ev.preventDefault();
      return;
    }
    if (modalOpen() || ev.repeat) return;
    if (player.key(action, ev)) return;
    ev.preventDefault();
    switch (action) {
      case "next":
        step(1);
        break;
      case "prev":
        step(-1);
        break;
      case "fullscreen":
        send({ type: "window", action: "fullscreen" });
        break;
      case "floatOnTop":
        send({ type: "window", action: "floatOnTop" });
        break;
      case "hideOverlays":
        overlaysHidden = !overlaysHidden;
        if (overlaysHidden) closePanels();
        applyOverlayClasses();
        break;
      case "library":
        togglePanel("library");
        break;
      case "hud":
        toggleHud();
        break;
    }
  }

  doc.addEventListener("keydown", onKey);
  // A click that lands in a plugin iframe (see the throttle note in pluginHost.js) moves keyboard
  // focus into it, and the shell's keys would stop working. Plugins take no keyboard input, so
  // take focus straight back: `blur` says so while the window is focused; otherwise nothing does
  // (WebKitGTK gives the parent no `focus` event afterwards either), so the click window's end and
  // the plugin's next perf report look instead.
  function takeBackFocus() {
    const el = doc.activeElement;
    if (!(el instanceof HTMLIFrameElement && stage.contains(el))) return;
    el.blur();
    doc.defaultView?.focus(); // WebKit keeps the keys in the frame after blur() alone
    pluginHost.clickLanded();
  }
  doc.defaultView?.addEventListener("blur", () => setTimeout(takeBackFocus, 0));
  /** Plugins stop rendering, ready timers and auto-cycle wait, the host's watchdog pauses. */
  function applyVisibility() {
    const v = visible();
    pluginHost.setVisible(v);
    player.sync();
    armCycle();
    armUnload();
    // Hidden pages' timers are throttled past the hang threshold: the host pauses its watchdog.
    send({ type: "visibility", visible: v });
  }
  doc.addEventListener("visibilitychange", applyVisibility);
  sourceSel.addEventListener("change", () => {
    activeSource = sourceSel.value;
    send({ type: "setSource", id: sourceSel.value });
  });

  const idle = createIdle(doc, {
    timeoutMs: IDLE_MS,
    onChange: (v) => (root.classList.toggle("idle", v), player.sync()),
    hold: () => player.holdsOverlay() || openPanel !== null || modalOpen() || (doc.activeElement !== null && doc.activeElement !== doc.body && root.contains(doc.activeElement) && !stage.contains(doc.activeElement) && doc.activeElement.closest(".panel") !== null),
  });

  renderSettings();
  renderNow();
  renderParamsPanel();
  renderLib();

  // ---- host messages -------------------------------------------------------------------------
  /** @param {HostMessage} msg */
  function handle(msg) {
    player.handle(msg);
    switch (msg.type) {
      case "hello": {
        visualizers = msg.visualizers;
        repos = msg.repos;
        sources = msg.sources;
        activeSource = msg.activeSource;
        dev = msg.dev;
        hostUnloads = msg.hostUnloads;
        keepLoaded = msg.keepLoaded;
        if (dev) for (const line of logLines.splice(0)) log(line);
        refreshHz = msg.refreshHz;
        scale = msg.scale;
        for (const v of visualizers) if (!values.has(v.key)) values.set(v.key, v.values);
        Object.assign(settings, msg.settings);
        pluginHost.setSettings({ quality: settings.quality, reduceFlashing: settings.reduceFlashing, ...qualityProfile(settings.quality, refreshHz, scale) });
        hud.setVisible(settings.hudVisible);
        applyTransparent();
        applyOpacity();
        renderSettings();
        renderSources();
        armCycle();
        armUnload();
        // The host's watchdog keeps the last `visibility` across reconnects: restate it.
        send({ type: "visibility", visible: visible() });
        if (msg.settings.photosensitivityNoticeSeen !== true) {
          notice.hidden = false;
          noticeOk.focus();
        }
        if (connectionMessage) setStatus("info", "");
        const want = msg.active ? find(msg.active) : undefined;
        if (selected && find(selected) && !find(selected)?.disabled) {
          renderNow();
          renderLib();
          renderParamsPanel();
        } else if (want && !want.disabled) select(want.key, { persist: false });
        else fallback(null);
        break;
      }
      case "visualizers": {
        visualizers = msg.visualizers;
        repos = msg.repos;
        for (const v of visualizers) if (!values.has(v.key)) values.set(v.key, v.values);
        const cur = selected ? find(selected) : undefined;
        if (selected && (!cur || cur.disabled)) fallback(selected);
        else if (!selected) fallback(null);
        else {
          renderNow();
          renderLib();
          renderParamsPanel();
        }
        break;
      }
      case "reload": {
        const v = find(msg.key);
        if (v && msg.key === selected) pluginHost.reload(v, valuesFor(v));
        break;
      }
      case "manifestError":
        setStatus("error", `${msg.repo}: invalid manifest — ${msg.errors.map((e) => `${e.path} ${e.message}`.trim()).join("; ")}`);
        for (const e of msg.errors) log(`[${msg.repo}] manifest ${e.path}: ${e.message}`);
        break;
      case "sources":
        sources = msg.sources;
        activeSource = msg.active;
        renderSources();
        break;
      case "status":
        setStatus(msg.level, msg.text);
        break;
      case "silence":
        permission.hidden = !msg.silent;
        break;
      case "stats":
        hud.setStats(msg);
        break;
      case "installPrompt":
        installId = msg.id;
        installBody.replaceChildren(
          h("dl", { class: "facts" }, h("dt", {}, "From"), h("dd", { class: "mono" }, msg.url), h("dt", {}, "Commit"), h("dd", { class: "mono" }, msg.commit.slice(0, 7))),
          msg.visualizers.length
            ? h("ul", { class: "install-list" }, msg.visualizers.map((v) => h("li", {}, v.name)))
            : h("p", { class: "muted" }, "No visualizers found in this repository."),
        );
        install.hidden = false;
        installOk.focus();
        break;
      case "installResult":
        if (msg.ok) setStatus("info", "Visualizers installed.");
        else setStatus("error", `Install failed: ${msg.error ?? "unknown error"}`);
        break;
      case "updates":
        updates.clear();
        for (const r of msg.repos) updates.set(r.repo, { commit: r.commit, message: r.message });
        renderLib();
        break;
      case "disabled": {
        const v = find(msg.key);
        visualizers = visualizers.map((x) => (x.key === msg.key ? { ...x, disabled: true } : x));
        const name = v?.name ?? msg.key;
        setStatus("warn", `${name} was disabled: ${msg.reason}`);
        if (msg.key === selected) fallback(msg.key);
        else renderLib();
        break;
      }
      case "windowVisibility":
        if (msg.visible !== hostVisible) {
          hostVisible = msg.visible;
          applyVisibility();
        }
        break;
      case "display": {
        const before = qualityProfile(settings.quality, refreshHz, scale);
        refreshHz = msg.refreshHz;
        scale = msg.scale;
        const { maxDpr, fpsCap } = qualityProfile(settings.quality, refreshHz, scale);
        const changed = {
          ...(maxDpr !== before.maxDpr && { maxDpr }),
          ...(fpsCap !== before.fpsCap && { fpsCap }),
        };
        if (Object.keys(changed).length > 0) pluginHost.setSettings(changed);
        break;
      }
    }
  }

  return {
    handle,
    /** Hot path: a binary frame from the socket. @param {ArrayBuffer} buf */
    frame: (/** @type {ArrayBuffer} */ buf) => pluginHost.frame(buf),
    select,
    pluginHost,
    get selected() {
      return selected;
    },
    /** @param {import("./connection.js").ConnState} state */
    setConnection(state) {
      if (state === "open") {
        if (connectionMessage) setStatus("info", "");
      } else if (!status.textContent || connectionMessage) {
        setStatus("info", CONNECTING);
        connectionMessage = true;
      }
    },
  };
}
